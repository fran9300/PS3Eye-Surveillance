"""
PS3 Eye - Sistema de vigilancia con deteccion de movimiento
============================================================

Que hace este programa, a grandes rasgos:

1. Captura video de una camara (la PS3 Eye) cuadro por cuadro.
2. Analiza cada cuadro para detectar si algo se mueve (sustraccion de fondo).
3. Si detecta movimiento de forma sostenida, empieza a grabar un video MP4
   (incluyendo los ultimos segundos ANTES del movimiento) y avisa por Telegram.
4. Cuando el movimiento termina, deja de grabar y avisa de nuevo.
5. Mientras tanto, publica el video en vivo en una pagina web (stream MJPEG)
   para verlo desde el celular u otra PC.

Conceptos que vas a ver a lo largo del codigo:
- OpenCV (cv2): libreria de vision por computadora.
- Hilos (threads): para hacer varias cosas "a la vez" (stream web, Telegram).
- Flask: mini servidor web para publicar el video.
- deque: una cola eficiente para el buffer de pre-grabacion.
"""

# ---------------------------------------------------------------------------
# IMPORTS: las librerias que usamos
# ---------------------------------------------------------------------------
import os                              # Para leer variables de entorno (token de Telegram)
import time                            # Para medir tiempos y hacer pausas
from collections import deque          # Cola de dos extremos: agregar/quitar rapido en ambos lados
from datetime import datetime          # Para ponerle fecha y hora al nombre de los videos
from pathlib import Path               # Manejo de rutas de archivos de forma comoda
from threading import Event, Lock, Thread  # Hilos y herramientas para sincronizarlos
import urllib.parse                    # Para codificar los datos que se envian a Telegram
import urllib.request                  # Para hacer la peticion HTTP a Telegram

import cv2                             # OpenCV: captura, procesamiento y grabacion de video
from flask import Flask, Response      # Flask: servidor web para el stream en vivo


# ---------------------------------------------------------------------------
# CONFIGURACION: valores que podes ajustar sin tocar la logica del programa
# ---------------------------------------------------------------------------

# --- Servidor del stream en vivo ---
STREAM_HOST = "0.0.0.0"   # "0.0.0.0" = escuchar en TODAS las interfaces de red (LAN y Tailscale).
                          # Ideal para mas seguridad: poner solo la IP de Tailscale.
STREAM_PORT = 8080        # Puerto donde se abre la pagina: http://IP_DE_LA_PC:8080
JPEG_QUALITY = 75         # Calidad JPEG del stream (0-100). Mas alto = mejor imagen pero mas datos.
STREAM_EVERY_N_FRAMES = 3 # Se publica 1 de cada 3 cuadros en la web para ahorrar CPU y ancho de banda.

# --- Camara ---
CAMERA_ID = 1             # Indice de la camara: 0 suele ser la primera, 1 la segunda, etc.
WIDTH = 640               # Ancho del video en pixeles
HEIGHT = 480              # Alto del video en pixeles
FPS = 30                  # Cuadros por segundo que le pedimos a la camara
MAX_READ_FAILURES = 15    # Cuantas lecturas fallidas seguidas toleramos antes de reconectar la camara

# --- Deteccion de movimiento ---
# Para detectar movimiento trabajamos con una version MAS CHICA del cuadro:
# procesar menos pixeles es mucho mas rapido y para detectar movimiento alcanza.
DETECTION_WIDTH = 320
DETECTION_HEIGHT = 240

MIN_AREA = 300            # Area minima (en pixeles de la imagen chica) para considerar que algo es movimiento.
                          # Sirve para ignorar ruido y movimientos diminutos.
STOP_DELAY = 5.0          # Segundos SIN movimiento antes de cortar la grabacion.
BUFFER_SECONDS = 2        # Segundos de video "previo" que se guardan antes de que se detecte el movimiento.

WARMUP_SECONDS = 8.0      # Tiempo de calentamiento: al inicio el detector aprende como luce el fondo
                          # y no debemos confiar en sus detecciones todavia.
PERSISTENCE_FRAMES = 3    # El movimiento se "confirma" si aparece en al menos 3 ...
PERSISTENCE_WINDOW = 5    # ... de los ultimos 5 cuadros. Esto filtra falsas alarmas de un solo cuadro.

# --- Carpeta donde se guardan los videos ---
# Path.home() es tu carpeta de usuario (ej: C:\Users\TuNombre).
# El operador "/" une partes de una ruta de forma segura.
OUTPUT_DIR = Path.home() / "Videos" / "Grabaciones"
# Crea la carpeta si no existe. parents=True crea tambien las carpetas intermedias;
# exist_ok=True evita un error si ya existia.
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

# --- Telegram ---
# Los datos sensibles NO se escriben en el codigo: se leen de variables de entorno.
# Asi, si compartis el archivo, no regalas tu token.
# os.environ.get("NOMBRE", "") devuelve el valor, o "" (vacio) si la variable no existe.
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
# bool("") es False y bool("texto") es True. Telegram solo se activa si hay AMBOS datos.
TELEGRAM_ENABLED = bool(TELEGRAM_TOKEN and TELEGRAM_CHAT_ID)


# ---------------------------------------------------------------------------
# ESTADO COMPARTIDO entre el hilo principal (camara) y el hilo del servidor web
# ---------------------------------------------------------------------------
app = Flask(__name__)     # La aplicacion web

latest_jpeg = None        # Ultimo cuadro ya codificado como JPEG, listo para enviar a la web
frame_sequence = 0        # Contador que sube con cada cuadro nuevo; permite saber si hay algo nuevo
jpeg_lock = Lock()        # Candado: evita que dos hilos lean/escriban latest_jpeg al mismo tiempo
stop_event = Event()      # "Bandera" compartida: cuando se activa, todos los hilos saben que deben terminar


# ---------------------------------------------------------------------------
# TELEGRAM
# ---------------------------------------------------------------------------
def _post_telegram(message: str) -> None:
    """Envia un mensaje a Telegram. Puede tardar (red), por eso se ejecuta en un hilo aparte."""
    # La API de Telegram: se arma una URL con el token y el metodo sendMessage.
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"

    # Los datos se envian como formulario web (clave=valor) y se codifican a bytes.
    data = urllib.parse.urlencode({
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
    }).encode()

    # Pasar "data" hace que la peticion sea un POST.
    request = urllib.request.Request(url, data=data)

    try:
        # timeout=5: si Telegram no responde en 5 segundos, abandonamos.
        with urllib.request.urlopen(request, timeout=5):
            print("[TELEGRAM] Notificación enviada.")
    except Exception as e:
        # Si falla (sin internet, token invalido, etc.) mostramos el error pero el programa sigue.
        print(f"[TELEGRAM] Error al enviar: {e}")


def send_telegram(message: str) -> None:
    """Lanza el envio en un hilo aparte para NO frenar la captura de video.

    Si lo hicieramos directamente en el bucle principal, esperar la respuesta de
    internet congelaria la camara y perderiamos cuadros justo cuando hay movimiento.
    """
    if not TELEGRAM_ENABLED:
        return  # Sin credenciales, no hacemos nada.
    # daemon=True: el hilo no impide que el programa termine si todavia esta enviando.
    Thread(target=_post_telegram, args=(message,), daemon=True).start()


# ---------------------------------------------------------------------------
# CAMARA
# ---------------------------------------------------------------------------
def open_camera() -> cv2.VideoCapture:
    """Abre la camara y la configura. Se usa al inicio y tambien al reconectar."""
    # cv2.CAP_DSHOW = usar DirectShow, el sistema de video de Windows.
    cap = cv2.VideoCapture(CAMERA_ID, cv2.CAP_DSHOW)

    # Le pedimos a la camara resolucion y FPS. Ojo: son "pedidos", no ordenes;
    # la camara puede entregar otra cosa si no los soporta.
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, WIDTH)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, HEIGHT)
    cap.set(cv2.CAP_PROP_FPS, FPS)

    # Buffer interno de 1 cuadro: asi siempre leemos la imagen mas reciente
    # y no cuadros viejos acumulados (menos "lag").
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)

    if not cap.isOpened():
        cap.release()  # Liberamos el recurso antes de abandonar
        raise RuntimeError(f"No se pudo abrir la camara en el indice {CAMERA_ID}.")
    return cap


# ---------------------------------------------------------------------------
# SERVIDOR WEB (Flask): publica el video en vivo
# ---------------------------------------------------------------------------
@app.route("/")  # Cuando alguien entra a http://IP:8080/ se ejecuta esta funcion
def home():
    """Pagina principal: HTML simple que muestra el stream."""
    # La clave esta en <img src="/video_feed">: el navegador pide ese "video"
    # y lo va mostrando como una imagen que se actualiza constantemente.
    return """
    <!DOCTYPE html>
    <html>
    <head>
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>PS3 Eye - Vigilancia</title>
        <style>
            body {
                background: #111;
                color: #fff;
                font-family: Arial, sans-serif;
                text-align: center;
                margin: 20px;
            }
            img {
                width: 100%;
                max-width: 800px;
                border-radius: 8px;
                background: #000;
            }
        </style>
    </head>
    <body>
        <h2>PS3 Eye - Vigilancia</h2>
        <img src="/video_feed" alt="Stream en vivo">
    </body>
    </html>
    """


@app.route("/video_feed")
def video_feed():
    """Entrega el stream MJPEG: una secuencia infinita de imagenes JPEG.

    MJPEG (Motion JPEG) es la forma mas simple de transmitir video por web:
    el servidor manda un JPEG tras otro en una misma respuesta HTTP que nunca
    termina, y el navegador reemplaza la imagen cada vez que llega una nueva.
    """

    def generate():
        # "Generador": una funcion que va entregando (yield) datos de a poco,
        # en lugar de devolver todo de una vez.
        last_sequence = -1  # Ultimo cuadro que ya enviamos a ESTE cliente

        while not stop_event.is_set():
            # Tomamos el ultimo JPEG bajo candado para que el hilo de la
            # camara no lo cambie justo mientras lo copiamos.
            with jpeg_lock:
                frame_bytes = latest_jpeg
                sequence = frame_sequence

            # Si todavia no hay cuadro, o es el mismo que ya enviamos, esperamos un poquito.
            if frame_bytes is None or sequence == last_sequence:
                # stop_event.wait(0.01) duerme 10 ms, pero se despierta enseguida
                # si se activa stop_event (mejor que time.sleep, que no se puede interrumpir).
                stop_event.wait(timeout=0.01)
                continue

            last_sequence = sequence

            # Formato multipart: cada imagen va precedida por un separador ("--frame")
            # y su tipo de contenido. El navegador entiende este formato nativamente.
            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n\r\n"
                + frame_bytes
                + b"\r\n"
            )

    return Response(
        generate(),
        # "x-mixed-replace" le dice al navegador: "cada parte nueva REEMPLAZA a la anterior".
        mimetype="multipart/x-mixed-replace; boundary=frame",
    )


def start_stream_server() -> None:
    """Arranca Flask. Esta funcion se ejecuta en un hilo propio (ver main)."""
    app.run(
        host=STREAM_HOST,
        port=STREAM_PORT,
        threaded=True,        # Atiende a varios navegadores a la vez
        use_reloader=False,   # El recargador automatico lanzaria el programa dos veces; lo apagamos
    )


# ---------------------------------------------------------------------------
# PROGRAMA PRINCIPAL
# ---------------------------------------------------------------------------
def main() -> None:
    # "global" porque vamos a MODIFICAR estas variables definidas afuera de la funcion.
    global latest_jpeg, frame_sequence

    if not TELEGRAM_ENABLED:
        print("[TELEGRAM] Desactivado: faltan TELEGRAM_TOKEN y/o TELEGRAM_CHAT_ID.")

    cap = open_camera()

    # Arrancamos el servidor web en un hilo APARTE, asi corre en paralelo con el
    # bucle de la camara. daemon=True: se cierra solo cuando termina el programa.
    Thread(target=start_stream_server, daemon=True).start()
    print(f"Servidor MJPEG iniciado en puerto {STREAM_PORT} (host {STREAM_HOST}).")
    print(f"Calentando detector durante {int(WARMUP_SECONDS)} segundos... Presiona 'q' para salir.")

    # --- El detector de movimiento ---
    # MOG2 es un algoritmo de "sustraccion de fondo": aprende como se ve la escena
    # "normal" (el fondo) y marca como "primer plano" todo lo que cambia respecto a eso.
    detector = cv2.createBackgroundSubtractorMOG2(
        history=300,          # Cuantos cuadros recuerda para aprender el fondo
        varThreshold=32,      # Sensibilidad: mas bajo = detecta cambios mas sutiles (y mas ruido)
        detectShadows=False,  # No intentamos distinguir sombras (es mas rapido asi)
    )

    # Buffer previo por tiempo: guarda tuplas (momento_en_que_se_capturo, cuadro_limpio).
    # Siempre contiene los ultimos BUFFER_SECONDS segundos. Cuando empieza una grabacion,
    # volcamos esto al archivo para que el video incluya lo que paso ANTES del movimiento.
    buffer = deque()

    # Historial de los ultimos cuadros: True si hubo movimiento, False si no.
    # maxlen hace que al agregar uno nuevo se descarte automaticamente el mas viejo.
    motion_history = deque(maxlen=PERSISTENCE_WINDOW)

    # "Kernel" (elemento estructurante): una matriz de 3x3 que se usa en las
    # operaciones morfologicas para limpiar la mascara (ver mas abajo).
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))

    # --- Variables de estado del bucle ---
    writer = None             # El "escritor" de video; None significa que NO estamos grabando
    current_filename = None   # Nombre del video que se esta grabando
    current_filepath = None   # Ruta completa de ese video
    last_motion = 0.0         # Ultimo instante en que se confirmo movimiento
    recording = False         # Bandera para mostrar "GRABANDO" en pantalla
    start_time = time.monotonic()  # Instante de arranque (para medir el calentamiento)
    frame_counter = 0         # Cuenta cuadros para decidir cuales van al stream
    read_failures = 0         # Lecturas fallidas consecutivas de la camara

    # Factores para convertir coordenadas de la imagen chica (320x240) a la
    # imagen real (640x480), asi podemos dibujar los rectangulos en el lugar correcto.
    scale_x = WIDTH / DETECTION_WIDTH
    scale_y = HEIGHT / DETECTION_HEIGHT

    # Estimacion del FPS real. La camara/PC pueden rendir menos de 30 fps y si
    # grabaramos el video "como si fueran 30", se vería acelerado.
    fps_estimate = float(FPS)
    last_frame_time = None

    # try/except/finally: pase lo que pase (error, Ctrl+C, tecla q), el bloque
    # "finally" se ejecuta siempre y libera la camara y cierra el video.
    try:
        # =================== BUCLE PRINCIPAL: se repite por cada cuadro ===================
        while not stop_event.is_set():

            # ---------- 1) LEER UN CUADRO DE LA CAMARA ----------
            # ret = True/False segun si se pudo leer; frame = la imagen (matriz de pixeles).
            ret, frame = cap.read()
            if not ret or frame is None:
                read_failures += 1
                last_frame_time = None  # Reiniciamos la medicion de FPS para no distorsionarla
                print(f"Fallo al leer cuadro ({read_failures}/{MAX_READ_FAILURES}).")

                # Si fallo muchas veces seguidas, asumimos que la camara se desconecto
                # o el driver se colgo, e intentamos reconectar.
                if read_failures >= MAX_READ_FAILURES:
                    cap.release()
                    time.sleep(0.5)  # Pequena pausa para que el driver se recupere
                    try:
                        cap = open_camera()
                        read_failures = 0
                        print("Camara reconectada.")
                    except RuntimeError:
                        print("No se pudo reconectar la camara.")
                        break  # Sin camara no hay nada que hacer: salimos del bucle
                time.sleep(0.02)
                continue  # Saltamos al siguiente ciclo sin procesar este cuadro fallido

            read_failures = 0
            # time.monotonic() es un reloj que solo avanza (no se ve afectado por
            # cambios de hora del sistema): ideal para medir duraciones.
            now = time.monotonic()

            # Si el driver entrega otra resolucion, se normaliza para que
            # VideoWriter, la deteccion y las cajas sigan siendo consistentes.
            # frame.shape = (alto, ancho, canales)
            if frame.shape[1] != WIDTH or frame.shape[0] != HEIGHT:
                frame = cv2.resize(frame, (WIDTH, HEIGHT))

            # ---------- 2) MEDIR EL FPS REAL ----------
            if last_frame_time is not None:
                dt = now - last_frame_time          # Segundos desde el cuadro anterior
                if dt > 0:
                    # Promedio movil exponencial: 95% del valor viejo + 5% del nuevo.
                    # Suaviza las fluctuaciones para no tener un numero saltarin.
                    fps_estimate = 0.95 * fps_estimate + 0.05 * (1.0 / dt)
            last_frame_time = now

            # ---------- 3) GUARDAR EL CUADRO LIMPIO EN EL BUFFER ----------
            # Hacemos una COPIA antes de dibujar nada encima. Asi el video grabado
            # no tendra los rectangulos verdes ni el texto: solo la imagen original.
            clean = frame.copy()
            buffer.append((now, clean))
            # Quitamos del frente de la cola los cuadros mas viejos que BUFFER_SECONDS.
            while buffer and (now - buffer[0][0]) > BUFFER_SECONDS:
                buffer.popleft()

            # ---------- 4) DETECTAR MOVIMIENTO ----------
            # a) Achicamos la imagen (mas rapido de procesar)
            small = cv2.resize(frame, (DETECTION_WIDTH, DETECTION_HEIGHT))
            # b) Pasamos a escala de grises: el movimiento se detecta bien sin color
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            # c) Desenfoque gaussiano: suaviza el ruido de la camara para evitar falsos positivos
            gray = cv2.GaussianBlur(gray, (5, 5), 0)

            # d) El detector compara con el fondo aprendido y devuelve una "mascara":
            #    una imagen en blanco y negro donde BLANCO = pixeles que cambiaron.
            mask = detector.apply(gray)

            # e) Limpieza de la mascara con operaciones morfologicas:
            #    - OPEN (erosion + dilatacion): elimina puntitos blancos sueltos (ruido).
            mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
            #    - DILATE: engorda las zonas blancas para unir fragmentos cercanos
            #      de un mismo objeto en una sola mancha.
            mask = cv2.dilate(mask, kernel, iterations=2)

            # f) Buscamos los "contornos": los bordes de cada mancha blanca.
            #    RETR_EXTERNAL = solo contornos exteriores; CHAIN_APPROX_SIMPLE = guarda
            #    solo los puntos clave de cada contorno (ahorra memoria).
            contours, _ = cv2.findContours(
                mask,
                cv2.RETR_EXTERNAL,
                cv2.CHAIN_APPROX_SIMPLE,
            )

            # g) Revisamos cada mancha: si es lo bastante grande, cuenta como movimiento.
            motion_detected = False
            for contour in contours:
                if cv2.contourArea(contour) >= MIN_AREA:
                    motion_detected = True
                    # boundingRect da el rectangulo mas chico que encierra la mancha.
                    x, y, w, h = cv2.boundingRect(contour)
                    # Dibujamos el rectangulo verde en la imagen REAL, multiplicando por
                    # la escala para pasar de coordenadas chicas a grandes.
                    # Se dibuja solo sobre `frame` (pantalla y stream), NO sobre `clean`.
                    cv2.rectangle(
                        frame,
                        (int(x * scale_x), int(y * scale_y)),
                        (int((x + w) * scale_x), int((y + h) * scale_y)),
                        (0, 255, 0),   # Color en formato BGR (azul, verde, rojo): verde
                        2,             # Grosor de la linea
                    )

            # ---------- 5) CONFIRMAR EL MOVIMIENTO ----------
            # Durante el calentamiento el detector todavia esta aprendiendo el fondo
            # y marcaria casi todo como movimiento: ignoramos sus resultados.
            warmed_up = (now - start_time) >= WARMUP_SECONDS
            if not warmed_up:
                motion_history.clear()
            else:
                motion_history.append(motion_detected)

            # sum() de una lista de True/False cuenta los True (True vale 1, False vale 0).
            # Confirmamos movimiento solo si aparecio en >= 3 de los ultimos 5 cuadros.
            confirmed_motion = warmed_up and (sum(motion_history) >= PERSISTENCE_FRAMES)

            # ---------- 6) GRABAR O DEJAR DE GRABAR ----------
            if confirmed_motion:
                last_motion = now  # Renovamos el "ultimo momento con movimiento"

                if writer is None:
                    # --- Caso A: hay movimiento y NO estabamos grabando -> EMPEZAR ---
                    # strftime arma el nombre con la fecha y hora actuales.
                    current_filename = datetime.now().strftime("movimiento_%Y-%m-%d_%H-%M-%S.mp4")
                    current_filepath = OUTPUT_DIR / current_filename

                    # Usamos el FPS real medido, limitado entre 5 y 30, para que el video
                    # se reproduzca a velocidad natural.
                    writer_fps = max(5.0, min(float(FPS), fps_estimate))

                    # fourcc = codec de video. "mp4v" es compatible con archivos .mp4.
                    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
                    writer = cv2.VideoWriter(str(current_filepath), fourcc, writer_fps, (WIDTH, HEIGHT))

                    if not writer.isOpened():
                        writer.release()
                        writer = None
                        raise RuntimeError("No se pudo crear el archivo MP4.")

                    # Volcamos al archivo los cuadros previos del buffer (los ultimos
                    # ~2 segundos). El "_" ignora el timestamp: solo queremos la imagen.
                    for _, buffered_frame in buffer:
                        writer.write(buffered_frame)

                    recording = True
                    print(f"[GRABANDO] {current_filepath} ({writer_fps:.1f} fps)")
                    send_telegram(
                        "🔴 MOVIMIENTO DETECTADO\n"
                        "Se inició una grabación en la PS3 Eye."
                    )
                else:
                    # --- Caso B: hay movimiento y YA estabamos grabando -> seguir escribiendo ---
                    writer.write(clean)

            elif writer is not None:
                # --- Caso C: NO hay movimiento confirmado pero seguimos grabando ---
                # Seguimos escribiendo hasta que pasen STOP_DELAY segundos sin movimiento.
                # Asi el video no se corta apenas la persona se queda quieta un instante.
                writer.write(clean)

                if (now - last_motion) >= STOP_DELAY:
                    # Pasaron 5 segundos tranquilos: cerramos el video.
                    # release() es importante: finaliza el archivo MP4 correctamente.
                    writer.release()
                    writer = None
                    recording = False
                    buffer.clear()  # Vaciamos el buffer para empezar limpio la proxima vez
                    print("[GUARDADO] Grabacion finalizada.")

                    # Solo avisamos si el archivo realmente existe y no esta vacio.
                    if current_filepath and current_filepath.exists() and current_filepath.stat().st_size > 0:
                        send_telegram(
                            "🟢 GRABACIÓN FINALIZADA\n"
                            f"Video guardado: {current_filename}"
                        )
                    current_filename = None
                    current_filepath = None

            # ---------- 7) DIBUJAR EL ESTADO EN PANTALLA ----------
            if not warmed_up:
                status = "CALENTANDO"
                color = (0, 255, 255)   # Amarillo (BGR)
            elif recording:
                status = "GRABANDO"
                color = (0, 0, 255)     # Rojo
            else:
                status = "VIGILANDO"
                color = (0, 255, 0)     # Verde

            # Escribimos el texto sobre `frame` (no sobre `clean`, asi no queda en el video grabado).
            cv2.putText(
                frame,
                status,
                (15, 35),                    # Posicion (x, y) de la esquina inferior izquierda del texto
                cv2.FONT_HERSHEY_SIMPLEX,    # Tipo de letra
                1,                           # Tamano
                color,
                2,                           # Grosor
            )

            # ---------- 8) PUBLICAR EL CUADRO EN EL STREAM WEB ----------
            frame_counter += 1
            # "%" es el resto de la division: esto es verdadero 1 de cada 3 cuadros.
            if frame_counter % STREAM_EVERY_N_FRAMES == 0:
                # Comprimimos el cuadro a JPEG (formato liviano para enviar por red).
                success, encoded = cv2.imencode(
                    ".jpg",
                    frame,
                    [int(cv2.IMWRITE_JPEG_QUALITY), JPEG_QUALITY],
                )
                if success:
                    # Bajo candado, dejamos el nuevo JPEG para que el hilo de Flask lo tome.
                    with jpeg_lock:
                        latest_jpeg = encoded.tobytes()
                        frame_sequence += 1

            # ---------- 9) MOSTRAR VENTANAS EN LA PC ----------
            cv2.imshow("PS3 Eye - Vigilancia", frame)       # Video con cajas y estado
            cv2.imshow("Deteccion de movimiento", mask)     # La mascara (util para depurar y aprender)

            # waitKey(1) espera 1 ms por una tecla (y tambien permite que OpenCV
            # refresque las ventanas). & 0xFF aisla el codigo de la tecla.
            if cv2.waitKey(1) & 0xFF == ord("q"):
                stop_event.set()  # Avisamos a todos los hilos que deben terminar
                break

    except KeyboardInterrupt:
        # Se ejecuta si apretas Ctrl+C en la consola.
        print("\nInterrupcion manual.")
        stop_event.set()

    finally:
        # ---------- LIMPIEZA FINAL (se ejecuta SIEMPRE) ----------
        stop_event.set()
        if writer is not None:
            writer.release()   # Si estabamos grabando, cerramos bien el MP4 para que no quede corrupto
        cap.release()          # Liberamos la camara para que otros programas puedan usarla
        cv2.destroyAllWindows()  # Cerramos las ventanas de OpenCV
        print("Sistema detenido.")


# ---------------------------------------------------------------------------
# PUNTO DE ENTRADA
# ---------------------------------------------------------------------------
# Esta condicion es verdadera solo cuando ejecutas ESTE archivo directamente
# (python ps3eye_vigilancia_comentado.py). Si otro archivo lo importara como
# modulo, main() no se ejecutaria automaticamente.
if __name__ == "__main__":
    main()