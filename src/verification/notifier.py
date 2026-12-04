import asyncio
import json
import os
from pathlib import Path
from typing import Any, Dict

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey

from src.orchestrator.agent import DiluviumOrchestrator

router = APIRouter(prefix="/api/discord", tags=["Discord Bot"])

DISCORD_APP_ID = os.getenv("DISCORD_APPLICATION_ID", "").strip()
DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN", "").strip()

BASE_DIR = Path(__file__).resolve().parents[2]
BMKG_CACHE_DIR = BASE_DIR / "data" / "processed" / "bmkg_cache"
JAKARTA_ADM4_FILE = BASE_DIR / "data" / "jakarta_adm4.json"

JAKARTA_CITIES = {
    "31.71": "Jakarta Pusat",
    "31.72": "Jakarta Utara",
    "31.73": "Jakarta Barat",
    "31.74": "Jakarta Selatan",
    "31.75": "Jakarta Timur",
}


def load_area_codes_by_city(city_prefix: str) -> list[dict[str, str]]:
    """Membaca seluruh daftar kode adm4 & nama kelurahan dari data/jakarta_adm4.json."""
    if JAKARTA_ADM4_FILE.exists():
        try:
            with JAKARTA_ADM4_FILE.open("r", encoding="utf-8") as f:
                all_data = json.load(f)
            return all_data.get(city_prefix, [])
        except Exception:
            pass

    # Fallback ke bmkg_cache jika file referensi belum ada
    areas: dict[str, dict[str, str]] = {}
    if BMKG_CACHE_DIR.exists():
        for file_path in sorted(BMKG_CACHE_DIR.glob("bmkg_*.json")):
            try:
                with file_path.open("r", encoding="utf-8") as f:
                    data = json.load(f)
                code = str(data.get("adm4_code", "")).strip() or file_path.stem.replace("bmkg_", "").replace("_", ".")
                if code.startswith(city_prefix):
                    areas[code] = {
                        "code": code,
                        "kelurahan": data.get("kelurahan", "-"),
                        "kecamatan": data.get("kecamatan", "-"),
                    }
            except Exception:
                continue

    return sorted(areas.values(), key=lambda x: x["code"])


def verify_discord_signature(signature: str, timestamp: str, body: bytes) -> bool:
    """Memverifikasi tanda tangan Ed25519 dari server Discord."""
    public_key = os.getenv("DISCORD_PUBLIC_KEY", "").strip()
    if not public_key or not signature or not timestamp:
        return False
    try:
        verify_key = VerifyKey(bytes.fromhex(public_key))
        verify_key.verify(timestamp.encode("utf-8") + body, bytes.fromhex(signature))
        return True
    except (BadSignatureError, ValueError):
        return False


def build_discord_embed(title: str, description: str, siaga_level: str) -> Dict[str, Any]:
    """Membuat kartu pesan berwarna (Discord Embed) sesuai status Siaga 1-4."""
    color_map = {
        "Siaga 1": 0xEF4444,  # Merah
        "Siaga 2": 0xF97316,  # Oranye
        "Siaga 3": 0xEAB308,  # Kuning
        "Siaga 4": 0x22C55E,  # Hijau
    }
    color = 0x3B82F6
    for key, hex_color in color_map.items():
        if key.lower() in siaga_level.lower():
            color = hex_color
            break

    return {
        "title": title,
        "description": description[:4000],
        "color": color,
        "footer": {"text": "Diluvium EWS • Sistem Peringatan Dini Banjir DKI Jakarta"},
    }

PREFERRED_ALERT_CHANNEL_KEYWORDS = (
    "flood",
    "banjir",
    "alert",
    "peringatan",
    "siaga",
    "ews",
    "announcement",
    "pengumuman",
)


def _rank_text_channels(channels: list[Dict[str, Any]]) -> list[Dict[str, Any]]:
    """Memprioritaskan channel teks bertema banjir/alert, lalu 'general', lalu urutan posisi."""
    text_channels = [c for c in channels if c.get("type") in (0, 5)]

    def sort_key(ch: Dict[str, Any]):
        name = str(ch.get("name", "")).lower()
        is_preferred = any(kw in name for kw in PREFERRED_ALERT_CHANNEL_KEYWORDS)
        is_general = name in ("general", "umum", "chat")
        pos = int(ch.get("position", 999))
        return (0 if is_preferred else (1 if is_general else 2), pos)

    return sorted(text_channels, key=sort_key)

async def send_discord_simulation_alert(
    area_id: str,
    area_name: str,
    siaga_level: str,
    rainfall_mm: float,
    katulampa_cm: float,
    depok_cm: float,
    manggarai_cm: float,
    predicted_depth_cm: float,
    inundation_radius_km: float,
    estimated_arrival_hours: float,
    is_maintenance_test: bool = True,
) -> Dict[str, Any]:
    """Menyiarkan simulasi peringatan Siaga 1–4 ke seluruh server tempat bot Diluvium berada."""
    bot_token = os.getenv("DISCORD_BOT_TOKEN", "").strip() or DISCORD_BOT_TOKEN
    if not bot_token:
        raise ValueError("DISCORD_BOT_TOKEN belum dikonfigurasi di environment variables.")

    badge = "🛠️ [SIMULASI MAINTENANCE] " if is_maintenance_test else "🚨 "
    title = f"{badge}Peringatan Dini Banjir ({siaga_level}) — {area_name}"
    desc = (
        f"**Status Peringatan:** `{siaga_level}`\n"
        f"**Kode Wilayah (adm4):** `{area_id}`\n"
        f"**Curah Hujan Simulasi:** `{rainfall_mm:.1f} mm/jam`\n"
        f"**TMA Pintu Air:** Katulampa `{katulampa_cm:.0f} cm` | "
        f"Depok `{depok_cm:.0f} cm` | Manggarai `{manggarai_cm:.0f} cm`\n"
        f"**Prediksi Genangan:** `{predicted_depth_cm:.1f} cm` "
        f"(Radius `{inundation_radius_km:.2f} km`)\n"
        f"**Estimasi Air Tiba:** `{estimated_arrival_hours:.1f} jam`\n\n"
        f"_Pesan ini dikirim dari panel **Manual Overrides & Diagnostics** "
        f"untuk pengujian sistem peringatan dini Diluvium._"
    )

    embed = build_discord_embed(
        title=title,
        description=desc,
        siaga_level=siaga_level,
    )

    headers = {
        "Authorization": f"Bot {bot_token}",
        "Content-Type": "application/json",
    }
    base_url = "https://discord.com/api/v10"

    delivered_servers: list[str] = []
    failed_servers: list[str] = []

    async with httpx.AsyncClient(timeout=20.0, headers=headers) as client:
        # 1. Ambil daftar semua server (guilds) tempat bot berada
        guilds_resp = await client.get(f"{base_url}/users/@me/guilds")
        guilds_resp.raise_for_status()
        guilds = guilds_resp.json()

        if not guilds:
            raise ValueError("Bot Diluvium belum ditambahkan ke server Discord mana pun.")

        # 2. Kirim embed ke satu channel teks terbaik di setiap server
        for guild in guilds:
            guild_id = guild.get("id")
            guild_name = guild.get("name", guild_id)
            try:
                ch_resp = await client.get(f"{base_url}/guilds/{guild_id}/channels")
                if ch_resp.status_code != 200:
                    failed_servers.append(f"{guild_name} (channels HTTP {ch_resp.status_code})")
                    continue

                candidates = _rank_text_channels(ch_resp.json())
                sent = False
                for ch in candidates:
                    post_resp = await client.post(
                        f"{base_url}/channels/{ch['id']}/messages",
                        json={"embeds": [embed]},
                    )
                    if post_resp.status_code in (200, 201):
                        delivered_servers.append(f"{guild_name} (#{ch.get('name')})")
                        sent = True
                        break
                    # Jika 403 (bot tidak punya izin kirim di channel ini), coba channel berikutnya
                    if post_resp.status_code == 403:
                        continue

                if not sent:
                    failed_servers.append(f"{guild_name} (no writable text channel)")
            except Exception as e:
                failed_servers.append(f"{guild_name} ({e})")

    if not delivered_servers:
        raise RuntimeError(
            f"Gagal mengirim ke seluruh server ({len(guilds)}): {', '.join(failed_servers)}"
        )

    return {
        "delivered": True,
        "channel": "discord",
        "siaga_level": siaga_level,
        "area_id": area_id,
        "delivered_count": len(delivered_servers),
        "total_servers": len(guilds),
        "delivered_servers": delivered_servers,
        "failed_servers": failed_servers,
    }


async def patch_discord_original_message(
    application_id: str,
    interaction_token: str,
    embed: Dict[str, Any],
) -> None:
    """Mengirim balasan akhir ke pesan deferred Discord."""
    if not application_id or not interaction_token:
        return

    url = (
        f"https://discord.com/api/v10/webhooks/"
        f"{application_id}/{interaction_token}/messages/@original"
    )
    try:
        async with httpx.AsyncClient(timeout=25.0) as client:
            resp = await client.patch(url, json={"embeds": [embed]})
            resp.raise_for_status()
    except Exception as e:
        print(f"[DISCORD FOLLOWUP ERROR] Gagal mengirim balasan lanjutan: {e}")


async def _handle_cekbanjir_followup(
    area_id: str,
    application_id: str,
    interaction_token: str,
) -> None:
    """Menjalankan pipeline /cekbanjir di latar belakang lalu memperbarui pesan Discord."""
    try:
        orchestrator = DiluviumOrchestrator()
        result = await asyncio.wait_for(
            orchestrator.run_pipeline(area_id=area_id),
            timeout=25.0,
        )

        tel = result["telemetry"]
        pred = result["prediction"]
        ver = result["verification"]

        desc = (
            f"**Status:** {ver['siaga_level']}\n"
            f"**Curah Hujan Lokal:** {tel['rainfall_rate_mm']} mm/jam\n"
            f"**TMA Pintu Air:** Katulampa `{tel['katulampa_level_cm']} cm` | "
            f"Depok `{tel['depok_level_cm']} cm` | Manggarai `{tel['manggarai_level_cm']} cm`\n"
            f"**Prediksi Genangan:** `{pred['predicted_depth_cm']} cm` "
            f"(Radius `{pred['inundation_radius_km']} km`)\n"
            f"**Estimasi Air Tiba:** `{pred['estimated_arrival_hours']} jam`\n\n"
            f"{result['alert_message']}"
        )
        embed = build_discord_embed(
            title=f"🌊 Laporan Kondisi Banjir — Wilayah {area_id}",
            description=desc,
            siaga_level=ver["siaga_level"],
        )
    except asyncio.TimeoutError:
        embed = build_discord_embed(
            title=f"⏱️ Waktu Proses Habis — Wilayah {area_id}",
            description="Pemrosesan data banjir melewati batas waktu server. Silakan coba beberapa saat lagi.",
            siaga_level="Siaga 4",
        )
    except Exception as e:
        embed = build_discord_embed(
            title=f"⚠️ Gagal Memproses /cekbanjir — Wilayah {area_id}",
            description=f"Terjadi kesalahan saat mengambil atau menghitung data: `{e}`",
            siaga_level="Siaga 4",
        )

    await patch_discord_original_message(application_id, interaction_token, embed)


@router.post("/interactions")
async def discord_interactions(request: Request, background_tasks: BackgroundTasks):
    """Endpoint utama HTTP Webhook untuk Slash Command Discord."""
    signature = request.headers.get("X-Signature-Ed25519", "")
    timestamp = request.headers.get("X-Signature-Timestamp", "")
    raw_body = await request.body()

    if not verify_discord_signature(signature, timestamp, raw_body):
        raise HTTPException(status_code=401, detail="Invalid request signature")

    payload = json.loads(raw_body)
    interaction_type = payload.get("type")

    # 1. PING dari Discord saat verifikasi URL
    if interaction_type == 1:
        return {"type": 1}

    # 2. APPLICATION_COMMAND (Slash Command)
    if interaction_type == 2:
        data = payload.get("data", {})
        command_name = data.get("name")
        options = {opt["name"]: opt["value"] for opt in data.get("options", [])}

        # /kodearea wilayah:<prefix_kota>
        if command_name == "kodearea":
            city_prefix = str(options.get("wilayah", "31.74")).strip()
            city_name = JAKARTA_CITIES.get(city_prefix, "DKI Jakarta")
            area_list = load_area_codes_by_city(city_prefix)

            if not area_list:
                embed = build_discord_embed(
                    title=f"📍 Kode Area — {city_name}",
                    description="Belum ada data kelurahan terpantau untuk wilayah ini.",
                    siaga_level="Siaga 4",
                )
            else:
                lines = [
                    f"`{item['code']}` **{item['kelurahan']}** ({item['kecamatan']})"
                    for item in area_list
                ]
                sample_code = area_list[0]["code"]
                desc = (
                    "\n".join(lines)
                    + f"\n\n_Salin kode di atas untuk cek banjir, contoh:_ `/cekbanjir area_id:{sample_code}`"
                )
                embed = build_discord_embed(
                    title=f"📍 Daftar Kode Area (adm4) — {city_name}",
                    description=desc,
                    siaga_level="Siaga 4",
                )

            return {"type": 4, "data": {"embeds": [embed]}}

        # /cekbanjir -> pakai deferred response (type 5) agar tidak timeout di Vercel
        if command_name == "cekbanjir":
            raw_area = options.get("area_id")
            area_id = str(raw_area).strip() if raw_area else "31.74.01.1004"
            app_id = str(payload.get("application_id") or DISCORD_APP_ID).strip()
            interaction_token = str(payload.get("token") or "").strip()

            background_tasks.add_task(
                _handle_cekbanjir_followup,
                area_id,
                app_id,
                interaction_token,
            )
            return {"type": 5}

        orchestrator = DiluviumOrchestrator()

        # /statusjakarta
        if command_name == "statusjakarta":
            summary = await orchestrator.run_all_areas()
            affected = summary["affected_count"]
            total = summary["total_monitored_areas"]

            if affected == 0:
                embed = build_discord_embed(
                    title="✅ Status Banjir DKI Jakarta: AMAN (Siaga 4)",
                    description=(
                        f"Seluruh **{total} wilayah kelurahan** yang dipantau saat ini berada dalam kondisi normal.\n\n"
                        f"{summary['alert_message']}"
                    ),
                    siaga_level="Siaga 4",
                )
            else:
                embed = build_discord_embed(
                    title=f"🚨 PERINGATAN BANJIR: {affected} Wilayah Terdampak!",
                    description=summary["alert_message"],
                    siaga_level="Siaga 1",
                )

            return {"type": 4, "data": {"embeds": [embed]}}

        # /pintuair
        if command_name == "pintuair":
            tel = await orchestrator.ingest_telemetry("31.74.01.1004")
            desc = (
                f"• **Bendung Katulampa:** `{tel.katulampa_level_cm} cm`\n"
                f"• **Pos Pantau Depok:** `{tel.depok_level_cm} cm`\n"
                f"• **Pintu Air Manggarai:** `{tel.manggarai_level_cm} cm`\n\n"
                f"_Ambang batas Manggarai: Normal < 750 cm | Siaga 3 ≥ 750 cm | Siaga 2 ≥ 850 cm | Siaga 1 ≥ 950 cm._"
            )
            siaga = (
                "Siaga 1"
                if tel.manggarai_level_cm >= 850
                else ("Siaga 3" if tel.manggarai_level_cm >= 750 else "Siaga 4")
            )
            embed = build_discord_embed(
                title="📏 Tinggi Muka Air (TMA) Hulu–Hilir Ciliwung",
                description=desc,
                siaga_level=siaga,
            )
            return {"type": 4, "data": {"embeds": [embed]}}

    return {"type": 4, "data": {"content": "Perintah tidak dikenali oleh bot Diluvium."}}