<picture>
  <source media="(prefers-color-scheme: light)" srcset="assets/hero-dia.svg">
  <img src="assets/hero-noche.svg" width="100%" alt="Shorts Forge">
</picture>

[English](README.md)

**Escribe los planos y llévate un vídeo vertical con sonido y subtítulos.**

Comprueba si te da tiempo a leer cada frase antes de grabar la voz.

[Ver Orbit con sonido (MP4, 9 s)](examples/orbit.mp4) · [Planos](examples/orbit.md) · [Subtítulos](examples/orbit.ass)

Activa un entorno virtual de Python 3.12 y ejecuta estas dos órdenes desde la raíz. Los ejemplos funcionan sin claves.

```sh
python -m pip install -r requirements-dev.txt
python main.py demo
```

![Un cohete despega, atraviesa las nubes y llega a otro planeta mientras se ilumina cada palabra](assets/orbit.gif)

Abre `out/orbit.mp4`. Junto al vídeo queda `out/orbit.ass` para editar el texto. Si repites la orden se sustituyen los dos archivos.

## Dale otro ritmo

Cambia la duración del despegue en [orbit.json](examples/orbit.json) y repite la demo. Si prefieres Markdown, dedica un renglón a cada plano. Prueba con `- 3 | climb | Atravesamos las nubes.` Las escenas disponibles son `launch`, `climb` y `orbit`.

```sh
python main.py demo examples/orbit.md --out out/cut.mp4
```

Puedes encadenar de 1 a 30 planos de entre 1 y 30 segundos. Usa hasta cinco palabras por segundo y 24 caracteres por palabra. El programa ajusta el corte a 24 fotogramas por segundo y reparte el tiempo por igual entre las palabras. La demo incluye FFmpeg en sus dependencias.

## Last Train

[Ver el corto sin sonido (MP4, 6 s)](examples/last-train.mp4) · [Abrir la receta](examples/last-train.json)

![Son las 23:58 en el andén siete. Los rótulos entran a golpes mientras se cierran las puertas](assets/last-train.gif)

Aquí la letra cuenta la historia. A 120 pulsos por minuto, dos pulsos dejan un segundo para leer. Necesitas FFmpeg con libass y FFprobe en el PATH. Usa una carpeta de salida nueva en cada intento.

```sh
python main.py kinetic --spec examples/last-train.json --out out/last-train
```

El vídeo queda en `out/last-train/film.mp4`. Abre `qa.json` para revisar la duración, los fotogramas y la decodificación.

## Cómo se monta

<picture>
  <source media="(prefers-color-scheme: light)" srcset="assets/flow-dia.svg">
  <img src="assets/flow-noche.svg" alt="De la lista de planos a la línea de tiempo, el MP4 y los subtítulos ASS">
</picture>

| Pieza | Qué puedes ajustar |
|---|---|
| [Guion](story_engine.py) | Escribe los planos de la demo o configura un proveedor y define [el mundo de tu historia](canon.json). |
| [Tendencias](trends_engine.py) | Elige un país para el RSS de Google Trends. El filtro inicial descarta temas de tragedia, crimen y política. |
| [Voz](audio.py) | Prueba SAPI de Windows o eSpeak NG en local. Para producción también tienes [ElevenLabs](tts_engine.py) y [Edge TTS](tts_edge.py). |
| [Subtítulos](subtitle_builder.py) | Convierte los tiempos de cada palabra en un archivo ASS editable. |
| [Tipografía cinética](kinetic.py) | Elige la paleta y marca cuándo entra, crece o se queda quieta cada frase. |
| [Mezcla](audio_assembler.py) | Une la entrada y la narración y desplaza los tiempos del texto. La [demo](audio.py) genera el sonido del motor. |
| [Montaje](compositor.py) | Combina fondo, subtítulos y sonido en un vídeo. |
| [YouTube](youtube_uploader.py) | Comprueba los metadatos y la visibilidad antes de autorizar la subida. |

## Antes de publicar

La consola de producción lee [la lista de trabajos](jobs.example.json). La orden de subida solo simula y busca vídeos en `output/`. Si acabas de generar los ejemplos, la lista puede salir vacía porque se guardan en `out/`.

El cliente de Python empieza en simulación y con visibilidad privada. Una llamada aislada no puede convertir ese cliente en uno de publicación. Para subir de verdad tienes que configurar otro cliente con credenciales. La simulación no gasta cuota de YouTube. Un error HTTP 4xx, incluido el rechazo por cuota, detiene los reintentos.

Si se pierde la conexión después del envío, comprueba primero si el vídeo llegó a YouTube. El [registro de intentos](tests/test_upload_safety.py) conserva el estado `submission_unknown` y bloquea un segundo envío incluso después de reiniciar.

Revisa tú el contenido sensible. Si un nombre o comentario da indicios de que participa un menor, el guionista omite el nombre. Ese filtro no evalúa el vídeo terminado. Los proveedores externos pueden cobrarte. Guarda [las claves](.env.example) en tu equipo.

## Comprueba el plan, la simulación y las pruebas

Si editaste `examples/orbit.json`, guarda tu versión en otro archivo y recupera el original antes de ejecutar pytest. Las pruebas comparan sus planos y duraciones con los de `examples/orbit.md`.

```sh
python main.py run --dry-run
python main.py upload --list
python -m pytest -q
```

[Seguridad](SECURITY.md) · [Cómo contribuir](CONTRIBUTING.md) · [MIT](LICENSE)
