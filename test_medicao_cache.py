import sqlite3
import tempfile
import unittest
from pathlib import Path
from gerar_relatorio_medicao import create_db, file_is_current, file_signature


class RelocatedCacheTests(unittest.TestCase):
    def check_cache(self, same_signature=True, same_folder=True):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "Medicao" / "sample.csv"
            source.parent.mkdir()
            source.write_text("sample", encoding="utf-8")
            db = create_db(root / "cache.sqlite")
            try:
                _, size, mtime = file_signature(source)
                old = root / "old-computer" / ("Medicao" if same_folder else "Medicao_Nansen") / source.name
                db.execute("INSERT INTO processed_files VALUES(?,?,?,?)", (str(old), size if same_signature else size + 1, mtime, "2026-01-01"))
                db.commit()
                result = file_is_current(db, source)
                if same_signature and same_folder:
                    self.assertTrue(result)
                    self.assertTrue(file_is_current(db, source))
                else:
                    self.assertFalse(result)
            finally:
                db.close()

    def test_relocated_source_reuses_identical_signature(self):
        self.check_cache()

    def test_changed_source_is_reprocessed(self):
        self.check_cache(same_signature=False)

    def test_other_source_folder_is_not_reused(self):
        self.check_cache(same_folder=False)


if __name__ == "__main__":
    unittest.main()
