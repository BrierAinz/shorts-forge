"""Orquestador maestro de Shorts Forge (Formato F1: Bitácora Orbital).

Comandos:
  python main.py check      Preflight: valida entorno SIN gastar APIs.
  python main.py selftest   Render end-to-end con assets sintéticos (SIN APIs).
  python main.py run        Pipeline real (requiere claves OpenAI/ElevenLabs + assets).
"""
import sys
import json
import random
import shutil
import argparse
import subprocess
from pathlib import Path

import config
from audio_assembler import media_duration, assemble_audio, offset_timestamps
from subtitle_builder import build_ass
from compositor import assemble_short
from youtube_uploader import VISIBILITY_CHOICES, validate_privacy

CANON = json.loads((config.BASE_DIR / "canon.json").read_text(encoding="utf-8"))


def pick_canon() -> dict:
    return {"nivel": random.choice(CANON["niveles"]),
            "ente": random.choice(CANON["entes"])}


# ----------------------------- CHECK -----------------------------
def _forja_reachable() -> tuple[bool, str]:
    """Pinguea /agent/health de la Forja. Devuelve (ok, detalle_para_el_usuario)."""
    if not config.FORJA_AGENT_TOKEN:
        return False, "sin token no se puede consultar"
    try:
        import requests
        r = requests.get(f"{config.FORJA_API_URL}/api/v1/agent/health",
                         headers={"X-Forja-Token": config.FORJA_AGENT_TOKEN}, timeout=5)
    except Exception:
        return False, "no responde; levantala con scripts\\forja.ps1 start"
    if r.status_code == 401:
        return False, "401: el token no coincide con el de la Forja"
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}"
    return True, ""


def cmd_check(_args) -> int:
    ok = True

    def line(label, good, detail=""):
        nonlocal ok
        if not good:
            ok = False
        print(f"  [{'OK' if good else 'XX'}] {label}" + (f"  -> {detail}" if detail else ""))

    print("Preflight Shorts Forge\n\nBinarios:")
    line("ffmpeg", shutil.which("ffmpeg") is not None)
    line("ffprobe", shutil.which("ffprobe") is not None)
    nvenc = False
    enc = ""
    try:
        enc = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"],
                             capture_output=True, text=True).stdout
        nvenc = "h264_nvenc" in enc
    except Exception:
        pass
    if config.BACKGROUND_MODE == "kinetic":
        line("libx264 (CPU kinetic)", "libx264" in enc)
    else:
        line("h264_nvenc (GPU)", nvenc, "si falla, VIDEO_ENCODER=libx264")

    print("Dependencias Python:")
    for mod in ("openai", "requests", "dotenv"):
        try:
            __import__(mod)
            line(mod, True)
        except Exception:
            line(mod, False, "pip install -r requirements.txt")

    print("Claves (requeridas para 'run'):")
    line("OPENAI_API_KEY", bool(config.OPENAI_API_KEY),
         f"endpoint: {config.OPENAI_BASE_URL or 'api.openai.com'}")
    print(f"Voz (TTS_BACKEND={config.TTS_BACKEND}):")
    if config.TTS_BACKEND == "edge":
        try:
            __import__("edge_tts")
            line(f"edge-tts ({config.EDGE_VOICE})", True, "gratis, sin API key")
        except Exception:
            line("edge-tts", False, "pip install edge-tts")
    else:
        line("ELEVENLABS_API_KEY", bool(config.ELEVENLABS_API_KEY))
        line("ELEVENLABS_VOICE_ID", bool(config.ELEVENLABS_VOICE_ID))

    print(f"Fondo (BACKGROUND_MODE={config.BACKGROUND_MODE}):")
    if config.BACKGROUND_MODE == "ai":
        line("FORJA_AGENT_TOKEN", bool(config.FORJA_AGENT_TOKEN),
             "mismo token que la API de agentes de la Forja")
        forja_ok, detail = _forja_reachable()
        line(f"Forja en {config.FORJA_API_URL}", forja_ok, detail)
    elif config.BACKGROUND_MODE == "kinetic":
        print("  [OK] tipografia CPU; no necesita gameplay ni Forja")
    else:
        clips = list(config.GAMEPLAY_DIR.glob("*.mp4"))
        line(f"gameplay/*.mp4 ({len(clips)})", len(clips) > 0, str(config.GAMEPLAY_DIR))

    print("Assets:")
    fonts = config.FONTS_DIR.exists()
    print(f"  [{'OK' if fonts else '--'}] fonts (opcional)"
          + ("" if fonts else "  -> usa Impact del sistema si no está"))

    print("\n" + ("LISTO para 'run'." if ok else "Faltan piezas (revisa las XX)."))
    return 0 if ok else 1


# ----------------------------- SELFTEST -----------------------------
def _synth_assets():
    config.GAMEPLAY_DIR.mkdir(parents=True, exist_ok=True)
    bg = config.GAMEPLAY_DIR / "_selftest_bg.mp4"
    if not bg.exists():
        subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i",
                        "testsrc2=size=1080x1920:rate=30:duration=20",
                        "-pix_fmt", "yuv420p", str(bg)], check=True, capture_output=True)
    narr = config.DIRS["audio"] / "_selftest_narr.mp3"
    subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=220:duration=6",
                    "-q:a", "2", str(narr)], check=True, capture_output=True)
    intro = config.DIRS["audio"] / "_selftest_intro.mp3"
    subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                    "-q:a", "2", str(intro)], check=True, capture_output=True)
    words = ["ESTO", "ES", "UNA", "PRUEBA", "DEL", "MOTOR",
             "DE", "RENDER", "CON", "SUBTITULOS", "Y", "NVENC"]
    ts = [{"word": w, "start": round(i * 0.5, 3), "end": round(i * 0.5 + 0.45, 3)}
          for i, w in enumerate(words)]
    return str(bg), str(narr), str(intro), ts


def cmd_selftest(args) -> int:
    modo = getattr(args, "background", None) or "gameplay"
    print(f"Selftest (sin OpenAI/ElevenLabs, fondo={modo}): generando assets sintéticos...")
    _bg, narr, intro, ts = _synth_assets()
    slug = "_selftest"
    final, intro_dur = assemble_audio(intro, narr, str(config.DIRS["audio"] / f"{slug}_final.mp3"))
    words = offset_timestamps(ts, intro_dur)
    out = _compose_job({"slug": slug, "background": modo,
                        "force": getattr(args, "force", False)},
                       pick_canon(), None, final, words)
    print(f"\nOK -> {out}  ({media_duration(out):.2f}s)")
    print("Si el MP4 se ve con subtítulos centrados + audio, el motor 3->4 funciona en tu PC.")
    return 0


# ----------------------------- RUN -----------------------------
def _ensure_intro(guion, slug) -> str:
    real = config.BASE_DIR / "assets" / "intros" / f"{slug}.mp3"
    if real.exists():
        return str(real)
    print(f"    [!] Sin intro real para {slug}: generando PLACEHOLDER TTS (reemplázalo por tu voz).")
    return _tts().generate_intro(guion["human_voice_intro"], slug)


def _resolve_background(job, canon, guion, final_audio) -> str | None:
    """Devuelve el fondo a usar, o None para el clip de gameplay de siempre.

    El modo sale del job (``"background": "ai"|"gameplay"``) y si no viene, de
    ``config.BACKGROUND_MODE``. En modo ai el fondo lo arma la Forja y dura
    exactamente lo que el audio.
    """
    mode = job.get("background", config.BACKGROUND_MODE)
    if mode != "ai":
        return None
    from visual_engine import build_ai_background
    return str(build_ai_background(canon, guion, media_duration(final_audio),
                                   job["slug"], force=job.get("force", False)))


def _tts():
    """Devuelve el módulo de voz según TTS_BACKEND (elevenlabs | edge)."""
    if config.TTS_BACKEND == "edge":
        import tts_edge
        return tts_edge
    import tts_engine
    return tts_engine


def _validate_kinetic_job(job):
    if job.get("background", config.BACKGROUND_MODE) == "kinetic":
        import re
        slug = job.get("slug")
        if not isinstance(slug, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", slug):
            raise ValueError("Kinetic slug must contain only letters, numbers, _ or -")


def _compose_job(job, canon, guion, final, words):
    """Kinetic owns the typography; other modes retain their existing compositor."""
    mode = job.get("background", config.BACKGROUND_MODE)
    if mode == "kinetic":
        import uuid
        from kinetic import from_words, render_film
        _validate_kinetic_job(job)
        slug = job["slug"]
        recipe = from_words(words, media_duration(final))
        destination = config.DIRS["videos"] / "kinetic" / f"{slug}-{uuid.uuid4().hex[:12]}"
        return render_film(recipe, destination, final)
    if mode not in ("gameplay", "ai"):
        raise ValueError(f"Unknown background mode: {mode}")
    ass = build_ass(words, str(config.DIRS["meta"] / f"{job['slug']}.ass"))
    bg = _resolve_background(job, canon, guion, final)
    return assemble_short(final, ass, job["slug"], background=bg)


def _produce_one(job) -> dict:
    from story_engine import generate_script
    generate_voice = _tts().generate_voice
    slug = job["slug"]
    try:
        _validate_kinetic_job(job)
        canon = pick_canon()
        guion = generate_script(canon, job.get("trends", []),
                                job.get("username"), job.get("comment"),
                                job.get("modo_semilla", True))
        audio_meta = generate_voice(guion, slug)
        intro = _ensure_intro(guion, slug)
        final, intro_dur = assemble_audio(intro, audio_meta["audio_file_path"],
                                          str(config.DIRS["audio"] / f"{slug}_final.mp3"))
        words = offset_timestamps(audio_meta["word_timestamps"], intro_dur)
        out = _compose_job(job, canon, guion, final, words)
        dur = media_duration(out)
        aviso = None
        if dur > config.MAX_SHORT_SECONDS:
            aviso = (f"dura {dur:.1f}s (objetivo {config.TARGET_SHORT_SECONDS:.0f}s): "
                     "acelerá la narración o acortá el guion")
            print(f"    [!] {slug}: {aviso}")
        r = {"slug": slug, "status": "ok", "duracion_s": round(dur, 1),
             "titulo": guion["meta"]["titulo_capitulo"], "video": str(out)}
        if aviso:
            r["aviso"] = aviso
        return r
    except Exception as e:
        return {"slug": slug, "status": "error", "error": repr(e)}


def _estimate(jobs) -> None:
    """Estima trabajo y gasto de una corrida antes de lanzarla (--dry-run).

    La duración real sale del TTS, así que se usa el objetivo del formato
    (~48s) para estimar cuántas imágenes pediría cada short en modo ai.
    """
    import math
    import os

    target = 48.0
    per_image = float(os.environ.get("SECONDS_PER_IMAGE", "5"))
    seg_por_imagen = 22.0            # medido en la RTX 3060 (SDXL 768x1344, 22 pasos)

    total_imgs = 0
    print(f"Dry run: {len(jobs)} job(s)\n")
    for job in jobs:
        modo = job.get("background", config.BACKGROUND_MODE)
        imgs = math.ceil(target / per_image) if modo == "ai" else 0
        total_imgs += imgs
        detalle = f"{imgs} imagenes (~{imgs * seg_por_imagen / 60:.1f} min GPU)" if imgs else "clip de gameplay"
        if modo == "kinetic":
            detalle = "tipografia local CPU, sincronizada con voz"
        print(f"  {job['slug']}: fondo={modo} · {detalle}")
        print(f"      trends: {', '.join(job.get('trends', [])) or '(ninguna)'}")

    print(f"\nAPIs: {len(jobs)} llamada(s) a OpenAI + {len(jobs)} a ElevenLabs"
          f" (~{len(jobs) * 130} palabras narradas).")
    if total_imgs:
        print(f"Forja: {total_imgs} imagenes, ~{total_imgs * seg_por_imagen / 60:.1f} min de GPU"
              " (las cacheadas por slug no se regeneran).")
    print("\nSin --dry-run esto se produce de verdad.")


def cmd_run(args) -> int:
    from concurrent.futures import ThreadPoolExecutor, as_completed
    # utf-8-sig y no utf-8: en Windows, un jobs.json guardado con Notepad o
    # PowerShell trae BOM y json.loads lo rechaza.
    jobs = json.loads(Path(args.jobs).read_text(encoding="utf-8-sig"))
    if getattr(args, "dry_run", False):
        _estimate(jobs)
        return 0
    print(f"Produciendo {len(jobs)} shorts (workers={args.workers})...")
    results = []
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futures = {ex.submit(_produce_one, j): j for j in jobs}
        for fut in as_completed(futures):
            r = fut.result()
            results.append(r)
            tag = "OK " if r["status"] == "ok" else "ERR"
            print(f"  [{tag}] {r['slug']}: {r.get('titulo') or r.get('error')}")
    manifest = config.OUTPUT / "manifest.json"
    manifest.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    okc = sum(1 for r in results if r["status"] == "ok")
    print(f"\n{okc}/{len(results)} OK. Manifest: {manifest}")
    return 0 if okc == len(results) else 1


# ----------------------------- TRENDS -----------------------------
def cmd_trends(args) -> int:
    """Módulo 1: trae tendencias y (opcionalmente) escribe el archivo de jobs."""
    from trends_engine import build_jobs, fetch_trends

    trends = fetch_trends(geo=args.geo, limit=args.limit, safe_only=not args.no_filter)
    if not trends:
        print("No se obtuvieron tendencias (¿fuente caída o todo filtrado?).")
        return 1

    print(f"Tendencias {args.geo} ({len(trends)}):")
    for t in trends:
        traffic = f"  ({t['traffic']})" if t["traffic"] else ""
        print(f"  - {t['keyword']}{traffic}")

    if args.write_jobs:
        jobs = build_jobs(trends, count=args.jobs_count, background=args.background)
        Path(args.write_jobs).write_text(json.dumps(jobs, ensure_ascii=False, indent=2),
                                         encoding="utf-8")
        print(f"\n{len(jobs)} job(s) -> {args.write_jobs}")
        print(f"Producilos con: python main.py run --jobs {args.write_jobs}")
    return 0


# ----------------------------- UPLOAD (review) -----------------------------
def cmd_upload(args) -> int:
    """Sub-módulo de subida: lista y dry-run de UN short específico.

    Tres modos según los flags:

      - ``--upload <slug>``: arma el ``UploadResult`` (dry-run siempre, por
        reglas duras del proyecto) y lo imprime en JSON o texto. NO hace
        POST ni toca credenciales reales — sirve para revisar qué
        metadata terminaría mandándose sin gastar APIs.
      - ``--list`` (default): revisión matutina: lista los shorts de
        ``output/`` con título, duración y estado, más un dry-run preview.
      - sin flags: igual que ``--list`` (compatibilidad).

    La activación real la hace el operador a mano (regla 5). Este comando
    no toca credenciales ni hace requests.
    """
    from youtube_uploader import (
        UploadError,
        format_dry_run_preview,
        format_short_list,
        list_shorts,
        validate_privacy,
    )

    target_slug = getattr(args, "upload_target", None)
    if target_slug is not None:
        from youtube_uploader import (
            DEFAULT_PRIVACY,
            YouTubeUploader,
            resolve_privacy,
        )

        entries = list_shorts(args.manifest, videos_dir=args.videos_dir)
        entry = next((s for s in entries
                      if s.slug == target_slug and s.state == "ready"), None)
        if entry is None:
            print(f"[!] slug {target_slug!r} no está 'ready' (chequeá "
                  f"'python main.py upload --list')", file=sys.stderr)
            return 3

        # Misma resolución de path que usa ``list_shorts``: si el caller
        # pasó ``--manifest`` gana el explícito; si no, va al default de
        # ``config.OUTPUT / "manifest.json"``. Cargamos el manifest crudo
        # (no usamos ``load_manifest`` porque ella ya filtró por
        # ``status == "ok"`` y queremos exactamente eso).
        import config as _cfg
        manifest_path = (
            Path(args.manifest) if args.manifest
            else _cfg.OUTPUT / "manifest.json"
        )
        if not manifest_path.exists():
            print(f"[!] manifest {manifest_path} no existe", file=sys.stderr)
            return 3
        all_entries = json.loads(
            manifest_path.read_text(encoding="utf-8-sig")
        )
        if not isinstance(all_entries, list):
            print(f"[!] manifest {manifest_path} no es una lista JSON",
                  file=sys.stderr)
            return 3
        raw = next((e for e in all_entries
                    if isinstance(e, dict) and e.get("slug") == target_slug
                    and e.get("status") == "ok"), None)
        if raw is None:
            print(f"[!] el manifest no tiene el slug {target_slug!r} "
                  "o perdió su entry entre listar y dry-runear",
                  file=sys.stderr)
            return 3

        # ``resolve_privacy`` espera la clave ``privacy`` (no ``privacyStatus``)
        # — viene del contrato del manifest. Acá respeto ``--privacy`` del
        # CLI y caigo al default del módulo si el operador no lo seteó.
        from youtube_uploader import (
            DEFAULT_PRIVACY,
            YouTubeUploader,
            validate_privacy,
        )

        privacy = validate_privacy(
            getattr(args, "privacy", None) or DEFAULT_PRIVACY
        )
        # dry_run=True siempre: este CLI es solo revisión. Para activar la
        # subida real el operador usa el wrapper directamente.
        uploader = YouTubeUploader(dry_run=True, defaults={"privacy": privacy})
        try:
            result = uploader.upload(
                raw,
                video_path=entry.video_path,
                dry_run=True,
            )
        except UploadError as e:
            print(f"[!] dry-run falló para {target_slug!r}: {e}",
                  file=sys.stderr)
            return 4

        # Reporte. JSON si --json, texto humano si no.
        if getattr(args, "as_json", False):
            payload = {
                "slug": result.slug,
                "video_path": str(result.video_path),
                "dry_run": result.dry_run,
                "video_id": result.video_id,  # None en dry-run por contrato
                "privacyStatus": privacy,
                "metadata": result.metadata.to_api_payload(),
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(_format_dry_run_result(result, privacy=privacy))
        return 0

    summaries = list_shorts(args.manifest, videos_dir=args.videos_dir)
    print(format_short_list(summaries))

    # Si el operador pidió el dry-run preview (default), también lo
    # mostramos arriba como ayuda visual al "qué subiría esto si le doy
    # a publicar". Si pidió --no-preview lo saltamos para mantener un
    # output más limpio para scripts.
    if getattr(args, "do_preview", True):
        privacy = validate_privacy(getattr(args, "privacy", None))
        print(format_dry_run_preview(summaries, privacy=privacy))

    # Exit code útil para chaining (CI, scripts). 0 = todo OK o sin datos;
    # 2 = hay entries ``missing`` o ``error`` (algo que el humano debería
    # mirar antes de subir). ``ready`` solo y ``orphan`` solo no fallan.
    estados = {s.state for s in summaries}
    if estados & {"missing", "error"}:
        return 2
    return 0


def _format_dry_run_result(result, *, privacy: str) -> str:
    """Render humano del ``UploadResult`` para ``python main.py upload --upload``.

    NO es un formatter público del módulo de upload: vive en ``main`` a
    propósito para no ensuciar ``youtube_uploader`` con dependencias de
    argparse/presentación. Si algún día hace falta, lo movemos.
    """
    m = result.metadata
    lineas = [
        f"DRY RUN — no se está llamando a YouTube",
        f"  slug            = {result.slug}",
        f"  video           = {result.video_path}",
        f"  privacyStatus   = {privacy}",
        f"  video_id        = {result.video_id}  (None = dry-run, sin POST)",
        f"  madeForKids     = False  (editorial)",
        "",
        "  metadata que se mandaría a /upload/youtube/v3/videos:",
        f"    snippet.title                = {m.title!r}",
        f"    snippet.description         = {m.description!r}",
        f"    snippet.tags                = {list(m.tags)}",
        f"    snippet.categoryId          = {m.categoryId}",
        f"    snippet.selfDeclaredMFK     = {m.selfDeclaredMadeForKids}",
    ]
    return "\n".join(lineas)


# ----------------------------- VISUALTEST -----------------------------
def cmd_visualtest(args) -> int:
    """Genera un fondo IA de prueba con la Forja (no gasta OpenAI ni ElevenLabs)."""
    from visual_engine import build_ai_background
    canon = pick_canon()
    guion = {"meta": {"titulo_capitulo": "Prueba visual"},
             "human_voice_intro": "", "narration_ai": "", "loop_close_phrase": ""}
    print(f"Nivel: {canon['nivel']['nombre']} — {canon['nivel']['estetica']}")
    print(f"Generando fondo de {args.duration:.0f}s con la Forja (puede tardar varios minutos)...")
    bg = build_ai_background(canon, guion, args.duration, "_visualtest")
    print(f"\nOK -> {bg}  ({media_duration(bg):.2f}s)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Shorts Forge F1 orchestrator")
    sub = ap.add_subparsers(dest="cmd", required=True)
    from kinetic import cli as cmd_kinetic
    demo = sub.add_parser("demo", help="Render locally without credentials")
    demo.add_argument("script", nargs="?", type=Path, default=config.BASE_DIR / "examples/orbit.json")
    demo.add_argument("--out", type=Path, default=Path("out/orbit.mp4"))
    demo.add_argument("--voice", choices=("demo","sapi","espeak"), default="demo")
    k = sub.add_parser("kinetic", help="motion typography local por CPU, sin proveedores")
    k.add_argument("--spec", required=True, help="receta JSON (tiempos en beats)")
    k.add_argument("--out", help="directorio nuevo para MP4, receta, ASS y QA")
    k.add_argument("--audio", help="archivo de audio local opcional")
    k.add_argument("--validate-only", action="store_true", help="valida sin render ni escrituras")
    sub.add_parser("check", help="valida el entorno sin gastar APIs")
    s = sub.add_parser("selftest", help="render end-to-end con assets sintéticos")
    s.add_argument("--background", choices=("gameplay", "ai", "kinetic"), default="gameplay",
                   help="ai genera el fondo con la Forja (no gasta OpenAI/ElevenLabs)")
    s.add_argument("--force", action="store_true",
                   help="regenera las imagenes cacheadas del slug de prueba")
    t = sub.add_parser("trends", help="trae tendencias y arma el archivo de jobs")
    t.add_argument("--geo", default="MX", help="país del feed (MX, ES, AR, US...)")
    t.add_argument("--limit", type=int, default=8, help="tendencias a conservar")
    t.add_argument("--write-jobs", metavar="RUTA", help="escribe un jobs.json con ellas")
    t.add_argument("--jobs-count", type=int, default=2, help="cuántos jobs armar")
    t.add_argument("--background", choices=("gameplay", "ai", "kinetic"),
                   help="fuerza el modo de fondo en los jobs generados")
    t.add_argument("--no-filter", action="store_true",
                   help="NO descartar tragedias/política (por defecto sí se descartan)")
    v = sub.add_parser("visualtest", help="genera un fondo IA de prueba con la Forja")
    v.add_argument("--duration", type=float, default=15.0, help="segundos de fondo a generar")
    v.add_argument("--force", action="store_true",
                   help="regenera las imagenes cacheadas en vez de reusarlas")
    u = sub.add_parser("upload", help="revisa los shorts de output/ (no sube nada)")
    u.add_argument("--list", dest="do_list", action="store_true", default=True,
                   help="lista los shorts disponibles (acción por default)")
    u.add_argument("--no-preview", dest="do_preview", action="store_false",
                   help="omite el dry-run preview (sólo imprime la tabla de revisión)")
    u.add_argument("--privacy", choices=VISIBILITY_CHOICES, default=None,
                   help="visibilityStatus del payload (default: private). "
                        "El flag NO sube nada — es la previsualización del valor.")
    u.add_argument("--manifest", metavar="RUTA", default=None,
                   help="path al manifest (default: output/manifest.json)")
    u.add_argument("--videos-dir", metavar="RUTA", default=None,
                   help="directorio de .mp4 (default: output/videos)")
    u.add_argument("--upload", dest="upload_target", metavar="SLUG", default=None,
                   help="dry-run del slug: arma el UploadMetadata y lo imprime "
                        "SIN tocar la API. Útil para revisar a mano qué "
                        "terminaría subiendo un short específico. Por reglas "
                        "del proyecto este comando NUNCA hace el POST.")
    u.add_argument("--json", dest="as_json", action="store_true",
                   help="con --upload, emite JSON en vez del texto formateado")
    r = sub.add_parser("run", help="pipeline real (requiere claves + assets)")
    r.add_argument("--jobs", default="jobs.example.json")
    r.add_argument("--workers", type=int, default=2, help="renders en paralelo (NVENC: 2-3)")
    r.add_argument("--dry-run", action="store_true",
                   help="estima trabajo y gasto sin producir nada")
    args = ap.parse_args()
    if args.cmd == "demo":
        from shorts import render
        render(args.script, args.out, args.voice)
        print(f"Created {args.out} and {args.out.with_suffix('.ass')}")
        return 0
    return {"kinetic": cmd_kinetic, "check": cmd_check, "selftest": cmd_selftest, "trends": cmd_trends,
            "visualtest": cmd_visualtest, "upload": cmd_upload,
            "run": cmd_run}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
