#!/usr/bin/env python3
"""Gera alertas de comunicação, parametrização e continuidade por UC.

Usa somente a biblioteca padrão. Os CSVs podem se sobrepor: os registros são
consolidados em SQLite por origem, UC, medidor e instante. A consolidação é
incremental: arquivos novos ou modificados são incorporados à base existente.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path


ENCODINGS = ("utf-8-sig", "cp1252", "latin-1")
DATE_FORMATS = (
    "%d/%m/%Y %H:%M:%S",
    "%d-%b-%Y %H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
)


def clean(value: str | None) -> str:
    return (value or "").strip().strip('"')


def norm_id(value: str | None) -> str:
    value = re.sub(r"\D", "", clean(value))
    return value.lstrip("0") or ("0" if value else "")


def number(value: str | None) -> float | None:
    value = clean(value)
    if not value:
        return None
    if "," in value and "." in value:
        value = value.replace(".", "").replace(",", ".")
    else:
        value = value.replace(",", ".")
    try:
        return float(value)
    except ValueError:
        return None


def parse_dt(value: str) -> datetime | None:
    value = clean(value)
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            pass
    return None


def open_text(path: Path):
    for encoding in ENCODINGS:
        try:
            handle = path.open("r", encoding=encoding, newline="")
            handle.readline()
            handle.seek(0)
            return handle
        except UnicodeDecodeError:
            handle.close()
    return path.open("r", encoding="latin-1", errors="replace", newline="")


def delimiter(path: Path) -> str:
    with open_text(path) as handle:
        header = handle.readline()
        return ";" if header.count(";") >= header.count(",") else ","


def pick(row: dict[str, str], *names: str) -> str:
    lowered = {clean(k).lower(): v for k, v in row.items() if k is not None}
    for name in names:
        if name.lower() in lowered:
            return clean(lowered[name.lower()])
    return ""


def load_registry(path: Path):
    by_meter: dict[str, set[str]] = defaultdict(set)
    uc_info: dict[str, dict[str, str]] = {}
    with open_text(path) as handle:
        for row in csv.DictReader(handle, delimiter=";"):
            uc = norm_id(pick(row, "uc"))
            meter_original = pick(row, "medidor")
            meter = norm_id(meter_original)
            if uc:
                uc_info[uc] = {
                    "uc": uc,
                    "medidor_cadastro": meter_original,
                    "medidor_normalizado": meter,
                    "cliente": pick(row, "cliente"),
                    "nome": pick(row, "nome"),
                    "municipio": pick(row, "municipio"),
                    "situacao_uc": pick(row, "situacao_uc"),
                }
            if meter and uc:
                by_meter[meter].add(uc)
    return by_meter, uc_info


def classify(path: Path) -> str | None:
    name = path.name.lower()
    if path.parent.name.lower() == "medicao":
        if name.startswith("mdm-daimon") or name.startswith("extracao_"):
            return "HEXING"
    if path.parent.name.lower() == "medicao_nansen":
        if name.startswith("nansen_") and not any(
            token in name for token in ("presence", "report")
        ):
            return "NANSEN"
    return None


def create_db(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.executescript(
        """
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=NORMAL;
        CREATE TABLE IF NOT EXISTS readings (
          source TEXT NOT NULL, uc TEXT NOT NULL, meter TEXT NOT NULL,
          ts TEXT NOT NULL, total_present INTEGER NOT NULL,
          total_positive INTEGER NOT NULL, t1_present INTEGER NOT NULL,
          t2_present INTEGER NOT NULL, t1_nonzero INTEGER NOT NULL,
          t2_nonzero INTEGER NOT NULL, energy_present INTEGER NOT NULL,
          PRIMARY KEY(source, uc, meter, ts)
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS rejected (
          file TEXT, line INTEGER, reason TEXT, meter TEXT, uc TEXT, timestamp TEXT
        );
        CREATE TABLE IF NOT EXISTS processed_files (
          file TEXT PRIMARY KEY,
          size INTEGER NOT NULL,
          mtime_ns INTEGER NOT NULL,
          processed_at TEXT NOT NULL
        ) WITHOUT ROWID;
        """
    )
    return db


def file_signature(path: Path) -> tuple[str, int, int]:
    stat = path.stat()
    return str(path.resolve()), stat.st_size, stat.st_mtime_ns


def file_is_current(db: sqlite3.Connection, path: Path) -> bool:
    file, size, mtime_ns = file_signature(path)
    row = db.execute(
        "SELECT size,mtime_ns FROM processed_files WHERE file=?", (file,)
    ).fetchone()
    if row == (size, mtime_ns):
        return True
    # Cache paths may predate a move of this project to another computer.
    # Reuse only the same source folder/name with an identical signature.
    for old_file, old_size, old_mtime in db.execute(
        "SELECT file,size,mtime_ns FROM processed_files WHERE size=? AND mtime_ns=?",
        (size, mtime_ns),
    ):
        if Path(old_file).parts[-2:] == path.resolve().parts[-2:]:
            mark_file_processed(db, path)
            return True
    return False


def mark_file_processed(db: sqlite3.Connection, path: Path) -> None:
    file, size, mtime_ns = file_signature(path)
    db.execute(
        """INSERT INTO processed_files(file,size,mtime_ns,processed_at)
           VALUES(?,?,?,?)
           ON CONFLICT(file) DO UPDATE SET
             size=excluded.size,
             mtime_ns=excluded.mtime_ns,
             processed_at=excluded.processed_at""",
        (file, size, mtime_ns, datetime.now().isoformat(sep=" ", timespec="seconds")),
    )
    db.commit()


UPSERT = """
INSERT INTO readings VALUES(?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(source,uc,meter,ts) DO UPDATE SET
 total_present=max(total_present,excluded.total_present),
 total_positive=max(total_positive,excluded.total_positive),
 t1_present=max(t1_present,excluded.t1_present),
 t2_present=max(t2_present,excluded.t2_present),
 t1_nonzero=max(t1_nonzero,excluded.t1_nonzero),
 t2_nonzero=max(t2_nonzero,excluded.t2_nonzero),
 energy_present=max(energy_present,excluded.energy_present)
"""


def ingest_file(
    db: sqlite3.Connection,
    path: Path,
    source: str,
    by_meter: dict[str, set[str]],
) -> Counter:
    stats = Counter()
    # Se um arquivo foi alterado, seus rejeitados são recalculados para não
    # duplicar linhas. As leituras válidas continuam protegidas pela chave da tabela.
    db.execute("DELETE FROM rejected WHERE file=?", (str(path),))
    with open_text(path) as handle:
        reader = csv.DictReader(handle, delimiter=delimiter(path))
        batch = []
        rejected = []
        for line_no, row in enumerate(reader, 2):
            stats["rows_read"] += 1
            meter_raw = pick(row, "nio", "meterno_", "medidor", "pocno_")
            meter = norm_id(meter_raw)
            uc_raw = pick(row, "uc")
            uc = norm_id(uc_raw)
            if not uc:
                matches = by_meter.get(meter, set())
                if len(matches) == 1:
                    uc = next(iter(matches))
                else:
                    reason = "MEDIDOR_SEM_UC" if not matches else "MEDIDOR_AMBIGUO"
                    rejected.append((str(path), line_no, reason, meter_raw, "", ""))
                    stats[reason] += 1
                    continue
            dt_raw = pick(row, "data time", "datetime")
            dt = parse_dt(dt_raw)
            if not dt:
                rejected.append(
                    (str(path), line_no, "DATA_INVALIDA", meter_raw, uc_raw, dt_raw)
                )
                stats["DATA_INVALIDA"] += 1
                continue
            total_raw = pick(row, "active energy (+) total")
            t1_raw = pick(row, "tariff_1")
            t2_raw = pick(row, "tariff_2")
            inc_raw = pick(
                row, "active energy (+) incremental", "totalimportactiveintervalenergy_kwh_", "inc"
            )
            total, t1, t2, inc = map(number, (total_raw, t1_raw, t2_raw, inc_raw))
            batch.append(
                (
                    source,
                    uc,
                    meter,
                    dt.isoformat(sep=" "),
                    int(total is not None),
                    int(total is not None and total > 0),
                    int(t1 is not None),
                    int(t2 is not None),
                    int(t1 is not None and t1 != 0),
                    int(t2 is not None and t2 != 0),
                    int(any(v is not None for v in (total, inc, t1, t2))),
                )
            )
            if len(batch) >= 20_000:
                db.executemany(UPSERT, batch)
                batch.clear()
            if len(rejected) >= 2_000:
                db.executemany("INSERT INTO rejected VALUES(?,?,?,?,?,?)", rejected)
                rejected.clear()
        if batch:
            db.executemany(UPSERT, batch)
        if rejected:
            db.executemany("INSERT INTO rejected VALUES(?,?,?,?,?,?)", rejected)
        db.commit()
    return stats


def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, delimiter=";")
        writer.writeheader()
        writer.writerows(rows)


def analyze(
    db: sqlite3.Connection,
    out: Path,
    uc_info: dict[str, dict[str, str]],
    stale_multiplier: int,
) -> dict:
    source_max = {
        source: datetime.fromisoformat(ts)
        for source, ts in db.execute("SELECT source,max(ts) FROM readings GROUP BY source")
    }
    summary_rows, gap_rows = [], []
    cursor = db.execute(
        """SELECT source,uc,meter,ts,total_present,total_positive,t1_present,t2_present,
                  t1_nonzero,t2_nonzero,energy_present
           FROM readings ORDER BY source,uc,meter,ts"""
    )
    current = None
    records = []

    def finish(key, items):
        if not key:
            return
        source, uc, meter = key
        times = [datetime.fromisoformat(r[0]) for r in items]
        pairs = [
            (a, b, round((b - a).total_seconds() / 60))
            for a, b in zip(times, times[1:])
            if b > a
        ]
        deltas = [delta for _, _, delta in pairs]
        valid = [d for d in deltas if 1 <= d <= 60]
        cadence = Counter(valid).most_common(1)[0][0] if valid else 5
        gaps = []
        missing_intervals = 0
        for start, end, delta in pairs:
            if delta > cadence * 1.5:
                missing = max(1, round(delta / cadence) - 1)
                missing_intervals += missing
                gaps.append((start, end, delta, missing))
        for start, end, delta, missing in gaps:
            gap_rows.append(
                {
                    "origem": source,
                    "uc": uc,
                    "medidor_normalizado": meter,
                    "inicio_gap": start.isoformat(sep=" "),
                    "fim_gap": end.isoformat(sep=" "),
                    "duracao_min": delta,
                    "intervalo_esperado_min": cadence,
                    "intervalos_ausentes": missing,
                }
            )
        total_only = sum(r[1] and not r[3] and not r[4] for r in items)
        # Tarifas acumuladas são avaliadas somente nas linhas de totalizador.
        # Linhas de perfil incremental normalmente não trazem esses registradores.
        sem_tarifas = sum(r[2] and not r[5] and not r[6] for r in items)
        latest = times[-1]
        delay = int((source_max[source] - latest).total_seconds() / 60)
        stale_limit = max(60, cadence * stale_multiplier)
        info = uc_info.get(uc, {})
        summary_rows.append(
            {
                "origem": source,
                "uc": uc,
                "medidor_arquivo_normalizado": meter,
                "medidor_cadastro": info.get("medidor_cadastro", ""),
                "nome": info.get("nome", ""),
                "municipio": info.get("municipio", ""),
                "primeira_leitura": times[0].isoformat(sep=" "),
                "ultima_leitura": latest.isoformat(sep=" "),
                "fim_dados_origem": source_max[source].isoformat(sep=" "),
                "atraso_min": delay,
                "intervalo_predominante_min": cadence,
                "registros": len(items),
                "gaps": len(gaps),
                "intervalos_ausentes": missing_intervals,
                "registros_somente_total": total_only,
                "registros_sem_tarifa_1_e_2": sem_tarifas,
                "alerta_sem_comunicacao": "SIM" if delay > stale_limit else "NAO",
                "alerta_somente_energia_total": "SIM" if total_only else "NAO",
                "alerta_erro_parametrizacao_sem_mobiflex": "SIM" if sem_tarifas else "NAO",
                "alerta_descontinuidade": "SIM" if gaps else "NAO",
            }
        )

    for row in cursor:
        key = row[:3]
        if current != key:
            finish(current, records)
            current, records = key, []
        records.append(row[3:])
    finish(current, records)

    measured_ucs = {row["uc"] for row in summary_rows}
    for uc, info in uc_info.items():
        if uc in measured_ucs:
            continue
        summary_rows.append(
            {
                "origem": "SEM_MEDICAO",
                "uc": uc,
                "medidor_arquivo_normalizado": "",
                "medidor_cadastro": info.get("medidor_cadastro", ""),
                "nome": info.get("nome", ""),
                "municipio": info.get("municipio", ""),
                "primeira_leitura": "",
                "ultima_leitura": "",
                "fim_dados_origem": "",
                "atraso_min": "",
                "intervalo_predominante_min": "",
                "registros": 0,
                "gaps": 0,
                "intervalos_ausentes": "",
                "registros_somente_total": 0,
                "registros_sem_tarifa_1_e_2": 0,
                "alerta_sem_comunicacao": "SIM",
                "alerta_somente_energia_total": "NAO",
                "alerta_erro_parametrizacao_sem_mobiflex": "NAO",
                "alerta_descontinuidade": "SEM_DADOS",
            }
        )

    fields = list(summary_rows[0]) if summary_rows else []
    gap_fields = list(gap_rows[0]) if gap_rows else [
        "origem", "uc", "medidor_normalizado", "inicio_gap", "fim_gap",
        "duracao_min", "intervalo_esperado_min", "intervalos_ausentes"
    ]
    write_csv(out / "relatorio_alertas_por_uc.csv", summary_rows, fields)
    write_csv(out / "detalhe_gaps.csv", gap_rows, gap_fields)
    rejected_count = db.execute("SELECT count(*) FROM rejected").fetchone()[0]
    with (out / "registros_rejeitados.csv").open(
        "w", encoding="utf-8-sig", newline=""
    ) as handle:
        rejected_writer = csv.writer(handle, delimiter=";")
        rejected_writer.writerow(
            ["arquivo", "linha", "motivo", "medidor", "uc", "data_hora"]
        )
        rejected_writer.writerows(db.execute("SELECT * FROM rejected"))
    return {
        "ucs_medidores": len(summary_rows),
        "gaps": len(gap_rows),
        "rejeitados": rejected_count,
        "fim_por_origem": {k: v.isoformat(sep=" ") for k, v in source_max.items()},
        "alertas": {
            field: sum(row[field] == "SIM" for row in summary_rows)
            for field in fields
            if field.startswith("alerta_")
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--raiz", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--saida", type=Path, default=Path("BI-Cadastro/relatorio_medicao"))
    parser.add_argument("--caducidade-multiplicador", type=int, default=3)
    parser.add_argument(
        "--reutilizar-base",
        action="store_true",
        help="não procura novidades; apenas recalcula os relatórios da base existente",
    )
    parser.add_argument(
        "--reconstruir-base",
        action="store_true",
        help="apaga a consolidação e processa novamente todos os CSVs",
    )
    args = parser.parse_args()
    root = args.raiz.resolve()
    out = (root / args.saida).resolve() if not args.saida.is_absolute() else args.saida
    out.mkdir(parents=True, exist_ok=True)
    registries = sorted((root / "Cadastro").glob("mdm-sandbox_clientes_novo-*.csv"))
    if not registries:
        raise SystemExit("Cadastro mdm-sandbox_clientes_novo-*.csv não encontrado.")
    registry = registries[-1]
    by_meter, uc_info = load_registry(registry)
    db_path = out / "consolidacao.sqlite"
    if args.reutilizar_base and args.reconstruir_base:
        parser.error("--reutilizar-base e --reconstruir-base não podem ser usados juntos")
    legacy_db_mtime_ns = None
    tracking_existed = False
    if db_path.exists() and not args.reconstruir_base:
        legacy_db_mtime_ns = db_path.stat().st_mtime_ns
        with sqlite3.connect(db_path) as existing_db:
            tracking_existed = existing_db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='processed_files'"
            ).fetchone() is not None
    if db_path.exists() and args.reconstruir_base:
        db_path.unlink()
    db = create_db(db_path)
    files = []
    for folder in (root / "Medicao", root / "Medicao_Nansen"):
        for path in sorted(folder.glob("*.csv")):
            source = classify(path)
            if source:
                files.append((path, source))
    # Migração da versão anterior: ela sempre consolidava todos os arquivos
    # presentes. Arquivos mais antigos que a própria base podem ser registrados
    # como já processados; arquivos criados/modificados depois dela serão lidos.
    if not tracking_existed and legacy_db_mtime_ns is not None:
        for path, _source in files:
            if path.stat().st_mtime_ns <= legacy_db_mtime_ns:
                mark_file_processed(db, path)
    run_stats = Counter()
    if not args.reutilizar_base:
        for index, (path, source) in enumerate(files, 1):
            if file_is_current(db, path):
                run_stats["files_skipped"] += 1
                print(
                    f"[{index}/{len(files)}] sem alteração: {path.name}", flush=True
                )
                continue
            print(f"[{index}/{len(files)}] incorporando {source}: {path.name}", flush=True)
            run_stats.update(ingest_file(db, path, source, by_meter))
            mark_file_processed(db, path)
            run_stats["files_ingested"] += 1
    result = analyze(db, out, uc_info, args.caducidade_multiplicador)
    result.update(
        {
            "cadastro": str(registry),
            "arquivos_encontrados": len(files),
            "arquivos_incorporados": (
                run_stats["files_ingested"] if not args.reutilizar_base else 0
            ),
            "arquivos_sem_alteracao": (
                run_stats["files_skipped"] if not args.reutilizar_base else len(files)
            ),
            "linhas_lidas": (
                run_stats["rows_read"] if not args.reutilizar_base else "base_reutilizada"
            ),
            "criterio_sem_comunicacao": (
                "atraso maior que max(60 min, intervalo predominante x "
                f"{args.caducidade_multiplicador}), comparado ao fim da própria origem"
            ),
        }
    )
    (out / "resumo_execucao.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
