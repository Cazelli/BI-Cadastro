from __future__ import annotations

import asyncio
import html
import os
import smtplib
import sys
from time import monotonic
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.async_api import Frame, Locator, Page, async_playwright


URL = os.getenv(
    "STREAMLIT_URL",
    "https://mobiflex-bi-cadastral.streamlit.app/",
)
EMAIL_DESTINO = (
    os.getenv("EMAIL_DESTINO", "").strip()
    or "pedro.cazelli@essenzsolucoes.com"
)
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
TIMEZONE = ZoneInfo(os.getenv("MONITOR_TIMEZONE", "America/Sao_Paulo"))
SCREENSHOT_PATH = Path("monitor_streamlit_error.png")

WAKE_BUTTON_NAMES = (
    "Yes, get this app back up!",
    "Yes, get this app back up",
    "Wake up",
    "Acordar",
)
ERROR_TEXTS = (
    "there was an error",
    "there was a problem",
    "this app has gone over its resource limits",
    "app is not running",
    "page not found",
    "internal server error",
    "connection error",
)


def required_environment(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"A variável de ambiente {name} não foi configurada.")
    return value


def current_time() -> datetime:
    return datetime.now(TIMEZONE)


def format_time(moment: datetime) -> str:
    return moment.strftime("%d/%m/%Y %H:%M:%S %Z")


def send_email(subject: str, body: str) -> None:
    sender = required_environment("EMAIL_REMETENTE")
    password = required_environment("EMAIL_SENHA")

    message = MIMEMultipart()
    message["From"] = sender
    message["To"] = EMAIL_DESTINO
    message["Subject"] = subject
    message.attach(MIMEText(body, "html", "utf-8"))

    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) as server:
        server.login(sender, password)
        server.send_message(message)


def send_wake_email(detected_at: datetime) -> None:
    timestamp = format_time(detected_at)
    send_email(
        "⚠️ App Streamlit estava dormindo — acordado com sucesso",
        f"""
        <html><body>
        <p>Olá, Pedro!</p>
        <p>O monitoramento identificou que o app Streamlit estava
        <b>inativo (sleeping)</b>.</p>
        <p><b>Horário da detecção:</b> {html.escape(timestamp)}</p>
        <p><b>URL:</b> <a href="{html.escape(URL)}">{html.escape(URL)}</a></p>
        <p>O botão para despertar o app foi acionado automaticamente e o
        carregamento foi confirmado.</p>
        <br><p>— Agente de Monitoramento</p>
        </body></html>
        """,
    )


def send_error_email(detected_at: datetime, error: str) -> None:
    timestamp = format_time(detected_at)
    send_email(
        "❌ Erro no Agente de Monitoramento Streamlit",
        f"""
        <html><body>
        <p>Olá, Pedro!</p>
        <p>O agente encontrou um <b>erro inesperado</b> durante a execução.</p>
        <p><b>Horário:</b> {html.escape(timestamp)}</p>
        <p><b>URL:</b> <a href="{html.escape(URL)}">{html.escape(URL)}</a></p>
        <p><b>Descrição:</b></p>
        <pre style="background:#f4f4f4;padding:10px;border-radius:5px;">{html.escape(error)}</pre>
        <p>Consulte também os logs e o artefato de captura de tela da execução
        no GitHub Actions.</p>
        <br><p>— Agente de Monitoramento</p>
        </body></html>
        """,
    )


async def find_wake_button(page: Page | Frame) -> Locator | None:
    for name in WAKE_BUTTON_NAMES:
        button = page.get_by_role("button", name=name, exact=False)
        if await button.count() and await button.first.is_visible():
            return button.first
    return None


async def page_summary(page: Page | Frame) -> tuple[str, str]:
    title = (await page.title()).strip()
    body = (await page.locator("body").inner_text(timeout=15_000)).strip()
    return title, body


async def confirm_page_is_available(page: Page | Frame) -> None:
    title, body = await page_summary(page)
    normalized_content = f"{title}\n{body}".lower()
    print(
        f"Página carregada: título={title!r}; URL final={page.url}; "
        f"conteúdo={body[:200]!r}"
    )

    matching_error = next(
        (text for text in ERROR_TEXTS if text in normalized_content),
        None,
    )
    if matching_error:
        raise RuntimeError(
            f"A página exibiu uma mensagem de erro: {matching_error!r}."
        )
    if not title and not body:
        raise RuntimeError("A página respondeu, mas não apresentou conteúdo.")


async def wait_until_app_is_ready(page: Page) -> bool:
    # A rendered app proves that a Streamlit session was established.
    # A nonempty HTML shell or the Community Cloud sign-in page does not.
    woke_app = False
    deadline = monotonic() + 180
    while monotonic() < deadline:
        # Community Cloud can embed the actual app in an iframe. The outer
        # page alone cannot establish whether the Streamlit session is ready.
        for frame in page.frames:
            if frame.is_detached():
                continue
            wake_button = await find_wake_button(frame)
            if wake_button is not None:
                await wake_button.click(timeout=15_000)
                woke_app = True
                break  # Clicking can replace the frame tree.
            if await frame.locator('[data-testid="stException"]').count():
                raise RuntimeError("O app carregou com uma exceção do Streamlit.")
            content = frame.locator('[data-testid="stAppViewContainer"]').first
            if not await content.count():
                continue
            if await content.is_visible() and (await content.inner_text()).strip():
                await confirm_page_is_available(frame)
                # Keep the actual browser session connected briefly.
                await page.wait_for_timeout(15_000)
                return woke_app
        await page.wait_for_timeout(5_000)
    raise RuntimeError(
        "Não foi possível confirmar uma sessão do app em 180 segundos. "
        "Verifique a captura: o app pode estar suspenso, carregando ou "
        "exigindo autenticação do Streamlit Community Cloud."
    )


async def check_site() -> str:
    detected_at = current_time()
    print(f"[{format_time(detected_at)}] Verificando {URL}")

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page(
            viewport={"width": 1440, "height": 1000},
            locale="pt-BR",
        )
        try:
            response = await page.goto(
                URL,
                wait_until="domcontentloaded",
                timeout=90_000,
            )
            if response is not None and response.status >= 400:
                raise RuntimeError(f"O site retornou HTTP {response.status}.")

            woke_app = await wait_until_app_is_ready(page)
            if woke_app:
                try:
                    send_wake_email(detected_at)
                except Exception as email_error:
                    print(f"App despertado, mas o e-mail falhou: {email_error}")
                print(f"[{format_time(current_time())}] App despertado e confirmado.")
                return "awakened"
            print(f"[{format_time(current_time())}] Sessão do app confirmada.")
            return "active"
        except Exception:
            # Record every frame so a Cloud login, sleeping screen, or failed
            # app connection is distinguishable in the Actions logs.
            for frame in page.frames:
                try:
                    title, body = await page_summary(frame)
                    print(
                        f"Diagnóstico: URL={frame.url}; título={title!r}; "
                        f"conteúdo={body[:1000]!r}"
                    )
                except Exception as diagnostic_error:
                    print(f"Não foi possível inspecionar frame: {diagnostic_error}")
            try:
                await page.screenshot(path=str(SCREENSHOT_PATH), full_page=True)
            except Exception as screenshot_error:
                print(f"Não foi possível salvar a captura: {screenshot_error}")
            raise
        finally:
            await browser.close()


async def main() -> int:
    detected_at = current_time()
    for attempt in range(1, 4):
        try:
            await check_site()
            return 0
        except Exception as error:
            error_message = f"{type(error).__name__}: {error}"
            print(
                f"[{format_time(current_time())}] "
                f"Tentativa {attempt}/3 falhou: {error_message}"
            )
            if attempt < 3:
                await asyncio.sleep(15)
    try:
        send_error_email(detected_at, error_message)
        print("E-mail de erro enviado.")
    except Exception as email_error:
        print(f"Falha adicional ao enviar o e-mail: {email_error}")
    return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
