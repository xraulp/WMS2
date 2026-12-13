import os
import sys
import dj_database_url
from pathlib import Path

# ====================================================
# CARGA DE .env SOLO EN ENTORNO LOCAL (DESARROLLO)
# ====================================================
IS_PRODUCTION = os.environ.get('RENDER', False)

if not IS_PRODUCTION:
    try:
        from dotenv import load_dotenv
        BASE_DIR = Path(__file__).resolve().parent.parent
        env_path = BASE_DIR / '.env'
        load_dotenv(dotenv_path=env_path)
        print("[INFO] .env cargado desde archivo local")
    except ImportError:
        print("[WARN] python-dotenv no instalado, omitiendo carga de .env")
else:
    print("[INFO] Entorno de producción (Render), usando variables de entorno del sistema")

# ====================================================
# CONFIGURACIÓN BASE
# ====================================================
if 'BASE_DIR' not in locals():
    BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get('SECRET_KEY')
DEBUG = os.environ.get('DEBUG', 'False') == 'True'
# Los hosts del entorno se SUMAN a los base, no los reemplazan: antes había un
# segundo ALLOWED_HOSTS más abajo que pisaba a este, así que la variable de
# entorno nunca se usó. Al empezar a respetarla, sustituir habría podido dejar
# fuera '.onrender.com' y tumbar producción.
ALLOWED_HOSTS = ['localhost', '127.0.0.1', '.onrender.com']
ALLOWED_HOSTS += [
    h.strip() for h in os.getenv('ALLOWED_HOSTS', '').split(',')
    if h.strip() and h.strip() not in ALLOWED_HOSTS
]

# ====================================================
# URL PÚBLICA DE LA APLICACIÓN
# ====================================================
# Se usa para armar los enlaces y códigos QR que salen impresos en los PDF.
# No puede deducirse del request porque los PDF también se generan fuera de uno
# (tareas, envíos por correo), así que vive en configuración.
#
# RENDER_EXTERNAL_URL la inyecta Render sola, así que en producción esto queda
# resuelto sin configurar nada. SITE_BASE_URL la pisa cuando haya dominio propio.
SITE_BASE_URL = (
    os.environ.get('SITE_BASE_URL')
    or os.environ.get('RENDER_EXTERNAL_URL')
    or 'http://localhost:8000'
).rstrip('/')

# Dominio raíz bajo el cual cada tenant tiene su propio subdominio
# (ej. 'wms.com' → los enlaces de DYSER salen como https://dyser.wms.com).
# Vacío = todos los tenants comparten SITE_BASE_URL, que es la situación de hoy:
# Render en plan free no permite subdominios propios.
TENANT_BASE_DOMAIN = os.environ.get('TENANT_BASE_DOMAIN', '').strip().lstrip('.')

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'warehouse',
    'storages',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    # Elige el idioma de la peticion. Va aqui por exigencia de Django: despues
    # de la sesion y antes de CommonMiddleware.
    'django.middleware.locale.LocaleMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    #'warehouse.middleware.TenantPermissionsMiddleware', # pendiente: 'role' es CharField, no FK a Role todavia
    #'warehouse.middleware.TenantContextMiddleware',      # pendiente: revisar si aplica con TemplateResponse
    'warehouse.middleware.TenantMiddleware',
    # El idioma guardado en el perfil. Va detras de la autenticacion porque
    # necesita saber quien entro, y `LocaleMiddleware` --que corre antes-- no
    # puede: cuando le toca, `request.user` todavia no existe.
    'warehouse.middleware.IdiomaDelPerfilMiddleware',
]

ROOT_URLCONF = 'warehouse_system.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                # El tema y el idioma de quien mira. Los pinta la plantilla
                # base de las tres pantallas, asi que no puede depender de que
                # cada vista se acuerde de pasarlos.
                'warehouse.context_processors.preferencias',
                # Si quien mira esta en un telefono: decide la barra de
                # abajo en las pantallas que no son el movil.
                'warehouse.context_processors.vista',
                # La barra de arriba del tablero, para las pantallas aparte
                # (pedimentos, cruces, impuestos).
                'warehouse.context_processors.barra_superior',
            ],
        },
    },
]

WSGI_APPLICATION = 'warehouse_system.wsgi.application'

# NOTA: aquí había un segundo ALLOWED_HOSTS que pisaba al de arriba y dejaba
# la variable de entorno ALLOWED_HOSTS sin efecto. Sus valores se fusionaron
# en el default de la línea 30.

# ====================================================
# CONFIGURACIÓN DE BASE DE DATOS (SIMPLE Y ROBUSTA)
# ====================================================
DATABASE_URL = os.environ.get('DATABASE_URL')

if DATABASE_URL:
    try:
        DATABASES = {
            'default': dj_database_url.parse(DATABASE_URL, conn_max_age=600, ssl_require=True)
        }
        print("[INFO] Base de datos configurada desde DATABASE_URL")
    except Exception as e:
        print(f"[ERROR] Falló la configuración de PostgreSQL: {e}")
        DATABASES = {
            'default': {
                'ENGINE': 'django.db.backends.sqlite3',
                'NAME': BASE_DIR / 'db.sqlite3',
            }
        }
else:
    print("[WARN] DATABASE_URL no definida, usando SQLite")
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }

# SQLite y las escrituras a la vez.
#
# Producción va sobre PostgreSQL, que aguanta varias escrituras simultáneas.
# SQLite no: en cuanto dos conexiones escriben a la vez, la segunda muere con
# «database is locked» -- y eso es exactamente lo que pasa desde que el aviso
# del chat sale en su propio hilo, porque escribe su renglón en la bitácora
# mientras la petición todavía está guardando el mensaje. Se descubrió en un
# navegador: el POST del chat devolvía 500 en local y funcionaba en producción.
#
# `timeout` hace que la segunda espere en vez de rendirse, y WAL permite que
# lectores y escritor convivan. Es la configuración recomendada de Django para
# SQLite, y aquí además es lo que mantiene el desarrollo local parecido a
# producción.
_SQLITE_OPTIONS = {
    'timeout': 20,
    'init_command': 'PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;',
}
for _conf in DATABASES.values():
    if 'sqlite3' in _conf.get('ENGINE', ''):
        _conf.setdefault('OPTIONS', {}).update(_SQLITE_OPTIONS)

# ====================================================
# VALIDACIÓN DE CONTRASEÑAS
# ====================================================
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# ====================================================
# INTERNACIONALIZACIÓN
# ====================================================
# El idioma con el que estan escritas las pantallas, que es el que ve quien no
# ha elegido ninguno y su navegador tampoco pide otro. Es el ingles porque es el
# idioma en el que ya estaba la interfaz; el espanol es una traduccion completa,
# no un remiendo.
LANGUAGE_CODE = 'en'

# Los dos idiomas que se ofrecen. Anadir un tercero es anadirlo aqui y crear su
# carpeta en `locale/`.
LANGUAGES = [
    ('en', 'English'),
    ('es', 'Español'),
]
LOCALE_PATHS = [BASE_DIR / 'locale']

# Los numeros con punto decimal tambien en espanol. Django usa por omision la
# convencion de Espana -- 22,23 --, pero en Mexico, y en esta bodega, la coma
# solo separa miles y el decimal es punto: 1,234.50. Solo se pisan los
# separadores; fechas y lo demas siguen siendo los del espanol de Django.
FORMAT_MODULE_PATH = ['warehouse_system.formatos']

TIME_ZONE = 'America/Chicago'
USE_I18N = True
USE_TZ = True

# ====================================================
# ARCHIVOS ESTÁTICOS
# ====================================================
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

# El proyecto sirve sus estáticos desde las carpetas `static/` de cada app, no
# desde una raíz común: el directorio `static/` del proyecto no existe ni está
# en el repositorio. Declararlo a secas hacía que Django avisara con
# staticfiles.W004 en cada `check` y en cada `collectstatic` del deploy. Se
# respeta si alguien lo crea.
STATICFILES_DIRS = [BASE_DIR / 'static'] if (BASE_DIR / 'static').is_dir() else []

# ====================================================
# ARCHIVOS MEDIA - CLOUDFLARE R2
# ====================================================
# R2 habla el protocolo de S3, así que se usa django-storages con el backend
# s3boto3 apuntado al endpoint de Cloudflare. Las credenciales llegan en
# variables R2_* y se exponen con los nombres AWS_* porque son esos los que
# django-storages busca.
#
# Este bloque estaba escrito dos veces en el archivo, y el segundo pisaba al
# primero renglón por renglón. Quedaba uno solo vigente, pero cualquier cambio
# hecho en el de arriba no tenía ningún efecto.
AWS_ACCESS_KEY_ID = os.environ.get('R2_ACCESS_KEY_ID')
AWS_SECRET_ACCESS_KEY = os.environ.get('R2_SECRET_ACCESS_KEY')
AWS_STORAGE_BUCKET_NAME = os.environ.get('R2_BUCKET_NAME')
AWS_S3_ENDPOINT_URL = os.environ.get('R2_ENDPOINT_URL')
AWS_S3_REGION_NAME = 'auto'
AWS_S3_SIGNATURE_VERSION = 's3v4'
AWS_S3_USE_SSL = True
AWS_S3_OBJECT_PARAMETERS = {'CacheControl': 'max-age=86400'}

# django-storages sobrescribe el objeto que ya ocupe la ruta mientras no se le
# diga esto, y eso destruyo dos archivos en produccion: dos documentos con el
# mismo nombre subidos el mismo dia daban la misma ruta y el segundo pisaba al
# primero, sin error y sin rastro. Con `False`, Django le añade un sufijo al
# nombre en vez de pisar. `ruta_documento` ya evita la colision por su cuenta;
# esto es la red debajo, porque el valor por omision falla en silencio.
AWS_S3_FILE_OVERWRITE = False

# Dominio público desde el que se sirven los archivos. Es lo que decide la URL
# que devuelve FieldFile.url; sin él django-storages firma URLs contra el
# endpoint de R2, que caducan. Vive en el entorno porque el dominio de
# desarrollo del bucket y el definitivo son distintos.
AWS_S3_CUSTOM_DOMAIN = os.environ.get('AWS_S3_CUSTOM_DOMAIN')

# MEDIA_URL no interviene en cómo se sirven los archivos de R2 - de eso se
# encarga AWS_S3_CUSTOM_DOMAIN -, pero Django la exige y urls.py la usa. Antes
# se armaba siempre con el dominio, así que sin la variable definida quedaba en
# la cadena literal 'https://None/'.
MEDIA_URL = f'https://{AWS_S3_CUSTOM_DOMAIN}/' if AWS_S3_CUSTOM_DOMAIN else '/media/'

# Django >= 5.1 ya no lee DEFAULT_FILE_STORAGE: el backend se declara aquí. El
# archivo definía aquella variable en dos sitios y hasta la imprimía al
# arrancar, pero no tenía efecto alguno sobre este proyecto (Django 6.0).
ALMACEN_DE_PRODUCCION = "storages.backends.s3boto3.S3Boto3Storage"
STORAGES = {
    "default": {
        "BACKEND": ALMACEN_DE_PRODUCCION,
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}

# Guardar los archivos en el disco de aquí en vez de en el bucket.
#
# El bucket es **uno solo** y no depende de DEBUG: una prueba lanzada en el
# portátil, contra la base de datos local, sube igualmente al mismo sitio que
# producción. Pasó -- probando los adjuntos del hilo en un navegador quedaron
# nueve archivos de prueba en `django-wms`, y hubo que borrarlos a mano.
#
# La ruta lleva el subdominio del tenant, así que no se mezclan con los de
# nadie, pero siguen siendo basura en un bucket que se paga. Con
# `MEDIA_LOCAL=1` delante del `runserver`, lo que se suba probando se queda en
# `media/` y no sale de la máquina.
if os.getenv('MEDIA_LOCAL') == '1':
    MEDIA_ROOT = BASE_DIR / 'media'
    MEDIA_URL = '/media/'
    STORAGES['default'] = {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
        'OPTIONS': {'location': str(MEDIA_ROOT)},
    }
    print('[INFO] MEDIA_LOCAL: los archivos se guardan en', MEDIA_ROOT)

# Y las pruebas, nunca al bucket.
#
# `manage.py test` carga el mismo `.env` que todo lo demas, y el `.env` de la
# maquina de desarrollo apunta al bucket de produccion. Solo algunos modulos de
# pruebas cambiaban el almacen a disco; los demas -- pedimentos, cruces, carga,
# el chat -- subian cada archivo de prueba a R2. Cuando se vio, el 5 de octubre
# de 2026, habia casi tres mil objetos de diez bytes en `sin-empresa/` y en
# `dyser/`, que es el subdominio de la empresa de pruebas. Aqui se corta para
# todas de una vez, en vez de confiar en que cada prueba nueva se acuerde.
if 'test' in sys.argv:
    import tempfile
    MEDIA_ROOT = tempfile.mkdtemp(prefix='wms-pruebas-')
    MEDIA_URL = '/media/'
    STORAGES['default'] = {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
        'OPTIONS': {'location': MEDIA_ROOT},
    }

# La política CORS del bucket se configura en el panel de Cloudflare, no aquí.
# Estaba pegada en este archivo como un literal JSON suelto que Python evaluaba
# y tiraba en cada arranque. Quedó documentada en docs/configurar-r2.md.
#
# Para comprobar que las credenciales y el bucket responden:
#     python manage.py check_r2

# ====================================================
# FACTURACIÓN DE LA PLATAFORMA
# ====================================================
# Quién factura, para la cabecera del PDF de las facturas. Vive en el entorno y
# no en el código por la misma razón por la que el nombre de la empresa dejó de
# estar escrito a mano en la pantalla de entrada: quien opera esta plataforma
# puede no ser quien la escribió. Sin configurar nada sale un nombre neutro, que
# es preferible a inventar uno.
PLATFORM_BILLING_NAME = os.environ.get('PLATFORM_BILLING_NAME', '')
PLATFORM_BILLING_EMAIL = os.environ.get('PLATFORM_BILLING_EMAIL', '')
PLATFORM_BILLING_ADDRESS = os.environ.get('PLATFORM_BILLING_ADDRESS', '')

# ====================================================
# CONFIGURACIÓN DE EMAIL
# ====================================================
# Render bloquea la salida SMTP (puertos 25, 465 y 587) en los servicios web del
# plan gratuito desde septiembre de 2025, así que en producción el correo sale
# por la API HTTPS de Resend. El SMTP se conserva porque sigue funcionando desde
# la red local, que es donde se prueba.
#
#   EMAIL_PROVIDER=resend  -> API de Resend (necesita RESEND_API_KEY)
#   EMAIL_PROVIDER=smtp    -> servidor SMTP propio (variables EMAIL_HOST y demás)
#   sin definir             -> Resend si hay RESEND_API_KEY, SMTP si no
#
# `EMAIL_BACKEND` explícito en el entorno gana sobre todo lo anterior, para poder
# forzar el backend de consola al depurar.
RESEND_API_KEY = os.getenv('RESEND_API_KEY', '')
# La firma de los avisos que Resend manda al webhook de entregas y rebotes
# (`warehouse/webhooks.py`). Es la «Signing Secret» del endpoint, `whsec_...`.
# Sin ella el webhook no acepta nada.
RESEND_WEBHOOK_SECRET = os.getenv('RESEND_WEBHOOK_SECRET', '')
EMAIL_PROVIDER = os.getenv('EMAIL_PROVIDER', '').strip().lower()

# Avisos push (Web Push, `warehouse/avisos_push.py`). Las dos llaves VAPID las
# genera una sola vez `python manage.py generar_llaves_push` y se pegan en el
# entorno. Sin ellas no hay push y todo lo demas funciona igual. **No se
# cambian** una vez en produccion: cada dispositivo quedo suscrito con la
# publica, y con otra tendria que volver a activar los avisos.
# El `SUBJECT` es el contacto que exigen Google y Apple: `mailto:` o una URL.
VAPID_PUBLIC_KEY = os.getenv('VAPID_PUBLIC_KEY', '').strip()
VAPID_PRIVATE_KEY = os.getenv('VAPID_PRIVATE_KEY', '').strip()
VAPID_SUBJECT = os.getenv('VAPID_SUBJECT', '').strip()

# Avisos por Telegram (`warehouse/telegram.py`). Los dos los da @BotFather al
# crear el bot: el token y el nombre de usuario del bot (sin la @). Sin ellos
# no hay Telegram y todo lo demas funciona igual.
TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
TELEGRAM_BOT_USERNAME = os.getenv('TELEGRAM_BOT_USERNAME', '').strip().lstrip('@')

if not EMAIL_PROVIDER:
    EMAIL_PROVIDER = 'resend' if RESEND_API_KEY else 'smtp'

if EMAIL_PROVIDER == 'resend':
    _EMAIL_BACKEND_DEFAULT = 'warehouse.email_backends.ResendBackend'
else:
    _EMAIL_BACKEND_DEFAULT = 'django.core.mail.backends.smtp.EmailBackend'

EMAIL_BACKEND = os.getenv('EMAIL_BACKEND') or _EMAIL_BACKEND_DEFAULT
EMAIL_HOST = os.getenv('EMAIL_HOST')
EMAIL_PORT = int(os.getenv('EMAIL_PORT', 587))
EMAIL_USE_TLS = os.getenv('EMAIL_USE_TLS') == 'True'
EMAIL_USE_SSL = os.getenv('EMAIL_USE_SSL') == 'True'
EMAIL_HOST_USER = os.getenv('EMAIL_HOST_USER')
EMAIL_HOST_PASSWORD = os.getenv('EMAIL_HOST_PASSWORD')
DEFAULT_FROM_EMAIL = os.getenv('DEFAULT_FROM_EMAIL')

# Tres remitentes, no uno. Los tres son direcciones del mismo dominio verificado
# -- lo que Resend verifica es el dominio, no la dirección, así que separarlas no
# cuesta nada -- y cada una dice de qué va el correo antes de abrirlo:
#
#   DEFAULT_FROM_EMAIL        recuperación de contraseña y todo lo que no tenga
#                             remitente propio. Ej: no-reply@…
#   BILLING_FROM_EMAIL        las facturas que la plataforma le cobra a una
#                             empresa. Ej: billing@…
#   NOTIFICATIONS_FROM_EMAIL  lo que una empresa manda a sus clientes: avisos de
#                             operaciones, informes y la hoja de impuestos.
#                             Ej: reportes@…
#
# Sin definir, las tres caen en `DEFAULT_FROM_EMAIL`, que es como funcionaba
# antes: una instalación que no quiera separarlas no tiene que hacer nada.
#
# Lo que NO se hace aquí es mandar desde el dominio de cada empresa. Para eso
# hay que verificar su DNS uno por uno, y sobre todo el correo de recuperación
# no debe salir nunca de ahí: lleva un enlace a esta plataforma, y un dominio
# ajeno avalando un enlace que no controla es la forma exacta de un fraude. La
# marca de la empresa viaja en el nombre visible y en el Reply-To, que no
# necesitan DNS de nadie.
BILLING_FROM_EMAIL = os.getenv('BILLING_FROM_EMAIL') or DEFAULT_FROM_EMAIL
NOTIFICATIONS_FROM_EMAIL = (os.getenv('NOTIFICATIONS_FROM_EMAIL')
                            or DEFAULT_FROM_EMAIL)

# Segundos de espera para conectar con el servidor de correo. Sin esto, un
# servidor que no contesta deja la petición colgada hasta que gunicorn mata al
# worker por timeout, y el operador ve un "Internal Server Error" en vez del
# aviso de que el correo no salió. Pasó en producción: la salida al puerto 465
# desde Render se queda esperando sin respuesta.
EMAIL_TIMEOUT = int(os.getenv('EMAIL_TIMEOUT', 10))

# Si el aviso del chat se manda fuera de la peticion.
#
# Se midio: con el correo caido, escribir un mensaje costaba 10 segundos justos
# -- el EMAIL_TIMEOUT de arriba -- porque el envio va dentro de la peticion y la
# pantalla no repinta el hilo hasta que termina. Y no era solo el primero: la
# espera de 15 minutos que calla los avisos seguidos solo cuenta cuando el envio
# salio bien, asi que cada mensaje volvia a intentarlo y volvia a costar diez
# segundos. Escribir en el chat era insoportable por una razon que no tenia nada
# que ver con el chat.
#
# En las pruebas se desactiva: casi todas comprueban `mail.outbox` o la bitacora
# justo despues de escribir, y con el aviso en otro hilo estarian mirando algo
# que todavia no ha pasado.
# Tampoco con SQLite. Producción va sobre PostgreSQL, que aguanta varias
# escrituras a la vez; SQLite no. El hilo del aviso escribe su renglón en la
# bitácora mientras la petición todavía está guardando el mensaje, y SQLite
# corta la segunda con «database is locked» -- sin esperar siquiera el
# `busy_timeout`, porque es un conflicto de instantánea y no una espera. Se vio
# en un navegador: el POST del chat daba 500 en local y funcionaba en el
# servidor.
#
# Antes que ir añadiendo PRAGMAs para que SQLite aguante un patrón que no es lo
# suyo, en local el aviso vuelve a ir dentro de la petición: ahí el correo es
# de consola o de memoria, así que no cuesta nada. El camino real, el de
# producción, lo cubre la prueba `LaPantallaNoEsperaAlCorreoTests`.
_HAY_SQLITE = any('sqlite3' in c.get('ENGINE', '') for c in DATABASES.values())

TESTING = 'test' in sys.argv
AVISOS_EN_HILO = ((os.getenv('AVISOS_EN_HILO', '1') == '1')
                  and not TESTING and not _HAY_SQLITE)

# Tope por archivo adjunto. Los expedientes traen fotos y hasta video; además de
# que ningún servidor acepta un correo de 40 MB, leerlo entero en memoria en un
# plan chico es la forma rápida de quedarse sin RAM. Resend rechaza los envíos
# que pasan de 40 MB en total, y el base64 infla el tamaño un 33%.
EMAIL_MAX_ATTACHMENT_MB = int(os.getenv('EMAIL_MAX_ATTACHMENT_MB', 5))

print(f"[INFO] Correo: proveedor={EMAIL_PROVIDER} backend={EMAIL_BACKEND}")

# ====================================================
# CONFIGURACIÓN DE TWILIO (WHATSAPP)
# ====================================================
TWILIO_ACCOUNT_SID   = os.environ.get('TWILIO_ACCOUNT_SID')
TWILIO_AUTH_TOKEN    = os.environ.get('TWILIO_AUTH_TOKEN')
TWILIO_WHATSAPP_FROM = os.environ.get('TWILIO_WHATSAPP_FROM')

# WhatsApp por la Cloud API de Meta (`warehouse/whatsapp.py`), que sustituye a
# Twilio. El token es el del usuario del sistema (permanente) y el Phone number
# ID el del número que envía. El App Secret firma los avisos del webhook y el
# verify token es una palabra cualquiera que se pone igual aquí y en la app de
# Meta al dar de alta la URL. Sin el App Secret el webhook no acepta nada.
WHATSAPP_TOKEN                = os.getenv('WHATSAPP_TOKEN', '')
WHATSAPP_PHONE_NUMBER_ID      = os.getenv('WHATSAPP_PHONE_NUMBER_ID', '')
WHATSAPP_APP_SECRET           = os.getenv('WHATSAPP_APP_SECRET', '')
WHATSAPP_WEBHOOK_VERIFY_TOKEN = os.getenv('WHATSAPP_WEBHOOK_VERIFY_TOKEN', '')

# ====================================================
# CONFIGURACIÓN POR DEFECTO DE DJANGO
# ====================================================
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
LOGIN_URL = '/'
LOGIN_REDIRECT_URL = '/'
