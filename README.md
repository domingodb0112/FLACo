# FLACo

Descarga listas de canciones en FLAC desde Soulseek. Le das un `.txt` con títulos y artistas, y busca cada canción, elige el mejor archivo, comprueba que el FLAC no sea un MP3 convertido y guarda el avance para continuar después.

> **Estado:** el descargador por línea de comandos funciona. La app de escritorio está en fase de prueba: ya inicia sesión, descarga canciones sueltas o listas y baja la música de un amigo.

## Instalador de Windows

### [Descargar FLACo-Setup.exe](https://github.com/domingodb0112/FLACo/releases/latest/download/FLACo-Setup.exe)

Ábrelo, instala y entra con tu cuenta de Soulseek. Para probar, usa la [lista de 50 canciones](https://github.com/domingodb0112/FLACo/releases/latest/download/lista_prueba_50.txt).

Necesita Windows 10 (1809) u 11 de 64 bits. **No hace falta instalar Python ni slskd**: ya vienen incluidos, y no modifica el Python que tengas. Si falta Microsoft WebView2, el instalador lo descarga, así que necesitas internet.

### Agregar canciones

En **Agregar canciones** tienes tres formas:

- **Escribir la canción y el artista.**
- **Pegar un link de YouTube.** FLACo lee el título del video, llena la canción y el artista, y tú los revisas antes de descargar. No baja el audio de YouTube: la canción se busca en Soulseek. Es un link por canción; no sirve con listas completas.
- **Pegar una lista** o abrir un `.txt`, con una canción por línea: `Título — Artista`.

### Si usas VPN, desactívala

Antes de abrir FLACo, **desactiva tu VPN**. Con la VPN encendida, las descargas son más lentas y **no podrás conectarte con un amigo**. Para bajar música entre ustedes, los dos deben tenerla desactivada.

### Si Windows muestra una alerta

El instalador no tiene firma digital, por lo que Windows puede mostrar **"Windows protegió su PC"**. Antes de continuar:

1. Comprueba que lo descargaste de la página de Releases de este repositorio.
2. Compara su huella con la publicada en esa misma página:

   ```powershell
   Get-FileHash .\FLACo-Setup.exe
   ```

3. Si coincide, pulsa **Más información** y luego **Ejecutar de todas formas**.

Si tu antivirus lo bloquea y la huella coincide, permite solo ese archivo. En Seguridad de Windows: **Protección contra virus y amenazas > Historial de protección**, elige el aviso y, en **Acciones**, pulsa **Permitir** o **Restaurar**. **No desactives el antivirus.** Si la huella no coincide, borra el archivo. Si tienes dudas, abre un [issue](https://github.com/domingodb0112/FLACo/issues) con el nombre de la amenaza detectada.

## Requisitos del descargador por comandos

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

## Bajar la música de un amigo

1. **Quien comparte:** en **Ajustes** elige la carpeta que comparte, en **Música de un amigo** escribe el usuario de su amigo y pulsa **Agregar amigo**, y deja FLACo abierto. Sin ese paso, Soulseek limita mucho a quien no comparte nada.
2. **Quien descarga:** en **Música de un amigo** escribe el usuario y pulsa **Ver su música**. También puede pegar una lista en **Agregar canciones** y elegir **Buscar en: La música de...**

**Desactiven la VPN los dos** antes de conectarse: con ella encendida, la conexión no funciona.

**No hace falta abrir puertos.** Si sus módems bloquean la conexión normal, FLACo intenta una conexión directa y cifrada (WebRTC). Para eso, los dos deben tener la versión más nueva abierta y haberse agregado como amigos. Cada quien ve la IP del otro, los datos para conectarse viajan por mensaje privado de Soulseek y se consultan servidores STUN de Google y Cloudflare, que no reciben la música. En algunas redes muy restringidas puede no funcionar; ahí queda la opción de abrir el puerto TCP 50300 en el módem de uno de los dos.

## Construir el instalador

`installer\build.ps1` genera `dist\FLACo-Setup.exe`, e `installer\test.ps1` lo instala, comprueba que la app abra y lo desinstala. Los requisitos están al inicio de `build.ps1`.

## Desarrollo

```powershell
.venv\Scripts\python -m pip install -r requirements.txt -r requirements-dev.txt
.venv\Scripts\python -m pytest
```

## Privacidad y uso responsable

- Si marcas **Confiar en esta computadora**, la app guarda tu contraseña cifrada por Windows en un archivo local (`%LOCALAPPDATA%\FLACo\cuenta.json`) que solo funciona con tu usuario de esa PC. Si no, no la guarda. Solo se usa para entrar a Soulseek.
- La app no comparte ninguna carpeta hasta que la elijas.
- Si pegas un link de YouTube, la app le pide a YouTube el título de ese video. No usa tu cuenta de YouTube.
- Si usas el descargador por comandos, nunca subas tu `.env` ni la carpeta `slskd`: contienen tu contraseña.
- La carpeta que compartes es visible para todos los usuarios de Soulseek.
- Descarga y comparte solo contenido para el que tengas derecho, según las leyes de tu país.

Este proyecto no está afiliado a Soulseek ni a slskd. slskd es un programa aparte, con licencia AGPL-3.0. Este repositorio no lo contiene; el instalador incluye la versión oficial sin modificar, con su licencia y el enlace a su código fuente.
