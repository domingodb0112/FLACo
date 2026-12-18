# FLACo

Descarga listas de canciones en FLAC desde Soulseek. Le das un `.txt` con títulos y artistas, y busca cada canción, elige el mejor archivo, comprueba que el FLAC no sea un MP3 convertido y guarda el avance para continuar después.

> **Estado:** el descargador por línea de comandos funciona. La app de escritorio (`app/`) es por ahora un prototipo visual con datos simulados.

## Requisitos

- Windows y Python 3.12 o posterior
- [slskd](https://github.com/slskd/slskd/releases) para Windows (probado con 0.26.2)
- Una cuenta propia de Soulseek

## Instalación

1. Descomprime slskd en la carpeta `slskd`, de modo que exista `slskd\slskd.exe`.
2. En PowerShell, dentro de este proyecto:

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

3. Abre `.env` y escribe tu usuario, tu contraseña y una clave de API inventada.

## Uso

Escribe una canción por línea, como en `ejemplo.txt`:

```text
1. Título — Artista
```

Cierra cualquier otro cliente de Soulseek (solo se permite una sesión por cuenta) y ejecuta:

```powershell
.\descargar.ps1 mi_lista.txt
```

| Opción | Qué hace |
|---|---|
| `--solo-flac` | No guarda MP3 ni FLAC inflados cuando no hay FLAC real |
| `--retry-missing` | Vuelve a buscar las no encontradas y las de calidad baja |
| `--limit 20` | Procesa solo 20 canciones |
| `--paralelo 5` | Descarga 5 a la vez (por defecto, 3) |

La música queda en `musica\` y los reportes de faltantes en `state\`.

## Ver el prototipo de la app

Abre `app\ui\index.html` en el navegador. No se conecta a nada.

## Desarrollo

```powershell
.venv\Scripts\python -m pip install -r requirements.txt -r requirements-dev.txt
.venv\Scripts\python -m pytest
```

## Privacidad y uso responsable

- Nunca subas tu `.env` ni la carpeta `slskd`: contienen tu contraseña.
- La carpeta que compartes es visible para todos los usuarios de Soulseek.
- Descarga y comparte solo contenido para el que tengas derecho, según las leyes de tu país.

Este proyecto no está afiliado a Soulseek ni a slskd. slskd es un programa aparte, con licencia AGPL-3.0, y no se incluye aquí.
