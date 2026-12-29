#!/usr/bin/env python3
"""
Daily SQLite WAL-safe backup (14-day retention) + log rotation + temp PDF cleanup
+ Telegram alerts for upcoming checks (48h) and critical low stock.
"""
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, "/opt/ferreteria")

from app.config import BACKUPS_DIR, DB_PATH, PDFS_DIR, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
from app.db import get_config_val, get_db
from app.money import fmt_ars, fmt_qty
from app.telegram_notify import send_telegram

BACKUP_DIR = Path(os.environ.get("FERRETERIA_BACKUP_DIR", str(BACKUPS_DIR)))
RETENTION_DAYS = 14


def run_backup() -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(str(BACKUP_DIR), 0o700)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = BACKUP_DIR / f"ferreteria_{ts}.db"

    src = sqlite3.connect(str(DB_PATH))
    dst = sqlite3.connect(str(dest))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    os.chmod(str(dest), 0o600)

    # Prune backups older than RETENTION_DAYS
    cutoff = time.time() - (RETENTION_DAYS * 86400)
    for f in BACKUP_DIR.glob("ferreteria_*.db"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except Exception:
            pass
    return dest


def run_housekeeping() -> None:
    """Clean temporary PDFs older than 2 days and rotate cron.log if > 2 MB."""
    cutoff_pdfs = time.time() - (2 * 86400)
    if PDFS_DIR.exists():
        for f in PDFS_DIR.glob("*.pdf"):
            try:
                if f.stat().st_mtime < cutoff_pdfs:
                    f.unlink()
            except Exception:
                pass

    # Prune manual backups in /opt/ferreteria/backups older than 14 days
    cutoff_old = time.time() - (RETENTION_DAYS * 86400)
    if BACKUPS_DIR.exists():
        for f in BACKUPS_DIR.glob("ferreteria_manual_*.db"):
            try:
                if f.stat().st_mtime < cutoff_old:
                    f.unlink()
            except Exception:
                pass
        cron_log = BACKUPS_DIR / "cron.log"
        if cron_log.exists() and cron_log.stat().st_size > 2 * 1024 * 1024:
            # Keep last 200 lines
            try:
                lines = cron_log.read_text(encoding="utf-8", errors="ignore").splitlines()[-200:]
                cron_log.write_text("\n".join(lines) + "\n", encoding="utf-8")
            except Exception:
                pass


def run_alerts(backup_path: Path) -> None:
    if not TELEGRAM_BOT_TOKEN:
        return
    with get_db() as conn:
        if get_config_val(conn, "telegram_alerts", "1") != "1":
            return
        d48 = (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%d")
        cheques = conn.execute(
            """
            SELECT banco, numero, librador_nombre, importe, fecha_cobro
            FROM cheques
            WHERE estado = 'en_cartera' AND fecha_cobro <= ?
            ORDER BY fecha_cobro ASC
            """,
            (d48,),
        ).fetchall()

        prods = conn.execute(
            """
            SELECT codigo, nombre, stock, stock_minimo, unidad
            FROM productos
            WHERE activo = 1 AND COALESCE(tipo_item, 'producto') != 'servicio'
              AND CAST(stock AS REAL) <= CAST(stock_minimo AS REAL)
            ORDER BY CAST(stock AS REAL) ASC
            LIMIT 15
            """
        ).fetchall()

    lines = [
        f"IdentidadFerretera - Reporte Diario ({datetime.now().strftime('%d/%m/%Y %H:%M')})",
        f"Backup DB OK: {backup_path.name} ({backup_path.stat().st_size // 1024} KB)",
        "",
    ]
    if cheques:
        lines.append(f"CHEQUES POR VENCER (48h): {len(cheques)}")
        for c in cheques[:10]:
            lines.append(f"  - {c['fecha_cobro']} | {c['banco']} #{c['numero']} | {fmt_ars(c['importe'])} ({c['librador_nombre']})")
    else:
        lines.append("Cheques por vencer (48h): ninguno.")

    lines.append("")
    if prods:
        lines.append(f"STOCK CRITICO ({len(prods)} articulos):")
        for p in prods[:10]:
            lines.append(f"  - {p['codigo']} {p['nombre'][:28]}: {fmt_qty(p['stock'])} {p['unidad']} (min {fmt_qty(p['stock_minimo'])})")
    else:
        lines.append("Stock critico: sin alertas.")

    send_telegram("\n".join(lines), TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)


if __name__ == "__main__":
    bp = run_backup()
    run_housekeeping()
    print(f"Backup & housekeeping OK: {bp}")
    run_alerts(bp)
