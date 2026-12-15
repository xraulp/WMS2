from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.http import JsonResponse, HttpResponse, FileResponse
from django.views.decorators.http import require_POST, require_GET
from django.core.mail import EmailMessage
from django.template.loader import render_to_string
from django.utils import timezone
from django.db.models import Q, Count, Sum, Max, F, OuterRef, Subquery, Prefetch
from django.db import connection, transaction
from django.conf import settings
from django.utils.translation import gettext as _
from django.utils.html import format_html
from io import BytesIO
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import calendar
import contextlib
from django.http import Http404
from django.urls import reverse
from django.utils.text import slugify
import os, json, zipfile, re, logging

from .models import (WarehouseOperation, PedidoDeEntrada, Camion, Catalog, OperationDocument, UserProfile, ConsentimientoSms,
                     ROLE_CHOICES,
                     DeletionLog, DocumentSequence, Tenant, Subscription,
                     NotificationLog, PlatformUser, PLATFORM_ROLE_CHOICES,
                     CATALOG_SCOPES, catalog_scope_of, Invoice,
                     Conversation, ConversationRead, Message,
                     Warehouse, Location, Pedimento, PedimentoBundle,
                     PedimentoDocument, ParametrosDeImpuestos, RanuraDePedimento,
                     RenglonDeImpuestos, CrossingTask, CrossingTaskItem,
                     CambioDeDiaDeCruce, LoadOrder, LoadOrderItem,
                     EscaneoDeBulto, Remision, DocumentoDeEntrega,
                     siguiente_consecutivo,
                     LADO_TENANT, LADO_CLIENTE)
from .utils import (generate_pdf_report, generate_label_pdf, generar_pdf_factura,
                    nombre_corto)
from .almacen import url_firmada
from .cuenta import revisar_el_correo
from .context_processors import es_telefono
from . import notifications, pedimentos, impuestos, bultos, papeles, entrega, sms
from . import avisos_de_la_operacion
from .periodo import acotar_operaciones, acotar_cruces

logger = logging.getLogger(__name__)


def parse_date_or_none(valor):
    """Una fecha `AAAA-MM-DD` de un formulario, o `None` si viene vacia o mal.

    Los campos de fecha opcionales -- el ETA, de momento -- no pueden tumbar
    una captura por venir a medias: quien esta recibiendo mercancia a las tres
    de la manana no tiene por que pelearse con un formato.
    """
    from datetime import datetime
    texto = (valor or '').strip()
    if not texto:
        return None
    try:
        return datetime.strptime(texto, '%Y-%m-%d').date()
    except ValueError:
        return None

# Plazo que propone el formulario de facturacion. Es solo la sugerencia de
# la fecha que aparece escrita: quien emite puede cambiarla.
DIAS_DE_VENCIMIENTO = 15

##### 072526 12:33 Función auxiliar para obtener el tenant
def get_tenant_or_404(request):
    """Devuelve el tenant del request o lanza 404."""
    tenant = getattr(request, 'tenant', None)
    if not tenant:
        raise Http404("Tenant no encontrado")
    return tenant
##### 072526 12:33

# ── PERMISSION HELPERS ────────────────────────────────────────────────────────

def get_profile(user):
    """
    El perfil de quien esta navegando, sin regalarle un rol si no lo tiene.

    Antes fabricaba el perfil que faltaba y le ponia 'superadmin' al
    superusuario de Django y 'manager' a cualquier otro. Lo segundo era lo
    grave: bastaba con existir en `auth_user` y abrir el subdominio de una
    empresa para quedar de manager en ella, con un perfil que ademas quedaba
    escrito en la base como si alguien lo hubiera decidido.

    Ahora quien no tiene perfil recibe uno vacio y sin guardar: todos los
    predicados dan False y las pantallas lo rechazan una por una. Fail-closed,
    y sin filas nuevas. Dar de alta a alguien es un acto explicito de la
    pestana Users.
    """
    try:
        return user.profile
    except UserProfile.DoesNotExist:
        return UserProfile(user=user, role='')

def is_home(user):
    return get_profile(user).is_home()

def is_customer_user(user):
    return get_profile(user).is_customer()

def customer_ops_filter(user, qs):
    profile = get_profile(user)
    if not profile.is_customer():
        return qs
    if profile.customer:
        return qs.filter(
            Q(customer=profile.customer) |
            Q(customer_name_manual__iexact=profile.customer.name)
        )
    return qs.none()


def customer_can_access_op(user, op):
    """
    Version por-objeto de customer_ops_filter, para las vistas que reciben un pk.
    El scoping por tenant ya lo hizo get_object_or_404; esto restringe ademas al
    cliente (Tenant nivel 2) dentro del tenant.

    Los usuarios internos del tenant pasan siempre. Un usuario 'customer' solo
    accede a las operaciones de su propio cliente y, si no tiene cliente asignado,
    no accede a ninguna: mismo criterio fail-closed que customer_ops_filter, para
    que lo que se puede abrir coincida exactamente con lo que se puede listar.
    """
    profile = get_profile(user)
    if not profile.is_customer():
        return True
    if not profile.customer_id:
        return False
    if op.customer_id == profile.customer_id:
        return True
    # customer_ops_filter tambien acepta el nombre capturado a mano; si no lo
    # replicamos aqui, el customer veria la operacion en la lista pero recibiria
    # 403 al abrirla.
    manual = (op.customer_name_manual or '').strip().lower()
    return bool(manual) and manual == profile.customer.name.strip().lower()


# ── AUTH ──────────────────────────────────────────────────────────────────────

def _destino_tras_entrar(user, request=None):
    """
    A donde va cada quien al entrar.

    Un usuario de plataforma no pertenece a ninguna empresa, asi que el tablero
    del tenant le daria 404: su sitio es la pantalla de plataforma. Quien tenga
    las dos cosas -hoy, el superusuario, que ademas es admin de su empresa- sigue
    entrando al tablero de siempre y llega a la plataforma por su pestana.
    """
    tiene_empresa = UserProfile.objects.filter(user=user, tenant__isnull=False).exists()
    if not tiene_empresa and platform_role(user):
        return 'platform_dashboard'
    # Quien entra desde un telefono va al movil: es la pantalla con la
    # barra de abajo, y en el tablero la salida se queda fuera de la
    # pantalla.
    if request is not None and es_telefono(request):
        return 'mobile_dashboard'
    return 'dashboard'


def login_view(request):
    if request.user.is_authenticated:
        return redirect(_destino_tras_entrar(request.user, request))
    if request.method == 'POST':
        user = authenticate(request,
                            username=request.POST.get('username'),
                            password=request.POST.get('password'))
        if user:
            login(request, user)
            destino = _destino_tras_entrar(user, request)
            if request.headers.get('HX-Request'):
                url = reverse(destino)
                return HttpResponse(headers={'HX-Redirect': url})
            return redirect(destino)
        if request.headers.get('HX-Request'):
            return render(request, 'warehouse/partials/login_error.html')
        return render(request, 'warehouse/login.html', {'error': _('Invalid credentials.')})
    return render(request, 'warehouse/login.html')


def logout_view(request):
    from .vistas_push import soltar_al_salir
    soltar_al_salir(request)
    logout(request)
    return redirect('login')


# ── INICIO ─────────────────────────────────────────────────────────────────

@login_required
@require_GET
def inicio_panel(request):
    """
    Las cifras de la empresa, que es lo primero que se ve al entrar.

    Antes se caia directo en el formulario de captura. Para quien captura todo
    el dia eso esta bien, pero deja sin contestar la pregunta con la que se
    abre la aplicacion --que hay pendiente-- y obliga a recorrer pestanas para
    saberlo. Las cinco cifras de aqui son las cinco que hacen actuar: mercancia
    guardada, mercancia pasada de plazo, lo capturado hoy, los mensajes
    esperando y cuanto sitio queda.

    Cada numero lleva a su lista. Un contador sin destino deja a alguien
    buscando a mano por doscientas filas, que es peor que no tenerlo.

    Lo pintan las dos pantallas con el mismo parcial. Aqui no hay tabla ancha
    que separar --son tarjetas en una rejilla que se acomoda sola-- asi que no
    hay motivo para tener dos, y tener dos es justo el camino por el que el
    movil se fue quedando atras.
    """
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)
    hoy = timezone.localdate()

    visibles = customer_ops_filter(
        request.user, WarehouseOperation.objects.filter(tenant=tenant))

    # Lo que sigue guardado: entradas que nadie ha liberado. Es el mismo
    # criterio que usan la alerta de permanencia y el contador de posiciones, y
    # tiene que serlo: tres numeros que cuentan lo mismo de tres maneras se
    # contradicen en cuanto alguien libera algo.
    en_bodega = visibles.filter(operation_type='ENTRY').filter(
        Q(entry_dispatched__isnull=True) | Q(entry_dispatched='')).count()

    alertas  = resumen_de_alertas(request.user, tenant)
    mensajes = resumen_sin_leer(request.user, tenant)

    # Cuanto sitio queda. Solo se pinta si la empresa tiene posiciones dadas de
    # alta; sin ellas la captura tampoco pide ubicacion y la tarjeta seria un
    # cero sin significado.
    guardadas = Count('operations', filter=(
        Q(operations__operation_type='ENTRY') &
        (Q(operations__entry_dispatched__isnull=True) |
         Q(operations__entry_dispatched=''))))
    posiciones = Location.objects.filter(tenant=tenant, active=True)
    total_posiciones = posiciones.count()
    ocupadas = (posiciones.annotate(guardadas=guardadas)
                .filter(guardadas__gt=0).count()) if total_posiciones else 0

    return render(request, 'warehouse/partials/inicio.html', {
        'profile': profile,
        'tenant': tenant,
        'inicio_en_bodega':  en_bodega,
        'inicio_vencidas':   alertas['total'],
        'inicio_urgentes':   alertas['urgentes'],
        'inicio_hoy':        visibles.filter(date=hoy).count(),
        'inicio_sin_leer':   mensajes['mensajes'],
        'inicio_posiciones': total_posiciones,
        'inicio_ocupadas':   ocupadas,
        'inicio_ultimas':    visibles.select_related('customer', 'location')[:6],
        # El parcial es uno solo, pero los caminos a las listas no: cada
        # pantalla tiene su propia funcion para llevar a la tabla.
        'inicio_es_movil':   request.GET.get('movil') == '1',
    })


# ── DASHBOARD ─────────────────────────────────────────────────────────────────

#@login_required
#def dashboard(request):
    #profile = get_profile(request.user)

#### 072526 12:40 Paso 3: Modificar las vistas de listado (filtro por tenant)
####3.1. dashboard
@login_required
def dashboard(request):
    # El telefono tiene su pantalla. Sin esto, quien abria /dashboard/ desde
    # el telefono caia en el tablero: sin la barra de abajo y con la salida
    # fuera de la pantalla. `?vista=escritorio` es la puerta para quien
    # quiera el tablero de todos modos, y se recuerda durante la sesion.
    if request.GET.get('vista') == 'escritorio':
        request.session['vista'] = 'escritorio'
    elif es_telefono(request):
        destino = reverse('mobile_dashboard')
        if request.GET:
            destino += '?' + request.GET.urlencode()
        return redirect(destino)
    tenant = get_tenant_or_404(request) #### 072526 12:40 Paso 3: Modificar las vistas de listado (filtro por tenant)
    profile = get_profile(request.user)

    # Filtrar operaciones por tenant
    ops = WarehouseOperation.objects.filter(tenant=tenant).select_related(
        'customer', 'shipper', 'carrier', 'bundle_type', 'created_by',
        'tenant', 'warehouse', 'location'
    ).order_by('-date', '-created_at', '-id')

###072526 12:40

    # Obtener lista de usuarios para el filtro (solo para superadmin/home/manager)
    # Acotada a la empresa: el desplegable listaba a todos los usuarios activos
    # del sistema, asi que el nombre de usuario de una empresa aparecia en la
    # pantalla de otra. Es el mismo hueco que tenia `operations_by_user`.
    users = []
    if profile.is_superadmin() or profile.is_home() or profile.is_manager():
        users = User.objects.filter(
            is_active=True, profile__tenant=tenant).order_by('username')
    else:
        users = User.objects.filter(pk=request.user.pk)

    def cat_json(category):
        return json.dumps([
            {'id': e.pk, 'name': e.name}
            for e in Catalog.objects.filter(category=category, active=True, tenant=tenant).order_by('name')
        ])

    # Lo reciente y lo que sigue en bodega; lo demas, en el historico
    # (`periodo.py`). La tabla dice cuantas quedaron fuera y como verlas.
    # `?q=` aqui es la busqueda del panel Digital (el QR), no la de la tabla.
    ops, en_historico = acotar_operaciones(request, customer_ops_filter(request.user, ops),
                                           con_busqueda=False)
    ops = anotar_hilos(request.user, ops[:200])

    context = {
        'operations': ops,
        'en_historico': en_historico,
        # El catalogo va en dos pantallas: la operativa, que mantiene quien
        # captura, y la de clientes, que es del administrador de la empresa.
        'operational_entries': _catalog_entries(tenant, 'operational'),
        'customer_entries':    _catalog_entries(tenant, 'customers'),
        'can_edit_operational': profile.can_edit_catalog('SHIPPER'),
        'can_edit_customers':   profile.can_edit_catalog('CUSTOMER'),
        # Repartir el acceso de un cliente va por el permiso de usuarios y no
        # por el del catalogo: editar una ficha y dar una llave no son lo
        # mismo. `_catalog_table_context` lo pone tambien, para cuando la tabla
        # se repinta sola; aqui hace falta para la primera carga.
        'puede_dar_acceso':     profile.can_manage_users(),
        'customers_json':    cat_json('CUSTOMER'),
        'shippers_json':     cat_json('SHIPPER'),
        'carriers_json':     cat_json('CARRIER'),
        'bundle_types_json': cat_json('BUNDLE_TYPE'),
        'active_tab': request.GET.get('tab', 'form'),
        # El contador global de mensajes sin leer. Se pinta en la primera carga
        # y lo mantiene al dia `refrescarAvisosDeChat`; sin esto, quien entra y
        # no toca nada durante treinta segundos no sabe que le escribieron.
        'sin_leer': resumen_sin_leer(request.user, tenant),
        # El contador de mercancia pasada de tiempo. Se calcula en cada carga de
        # la pantalla; en una empresa con miles de entradas abiertas conviene
        # vigilar lo que cuesta y, si molesta, pasarlo a una peticion aparte
        # como la de los avisos del chat.
        'alertas': resumen_de_alertas(request.user, tenant),
        # Los clientes con ficha, para el desplegable que filtra la tabla de
        # Operaciones. Es el mismo catalogo que alimenta el alta, pero aqui
        # solo hacen falta el pk y el nombre.
        'filtro_customers': Catalog.objects.filter(
            category='CUSTOMER', active=True, tenant=tenant).order_by('name'),
        # Los tipos de operacion salen del modelo. Escritos a mano en la
        # plantilla, anadir el trasbordo y el reacomodo obligaba a acordarse de
        # cuatro sitios distintos.
        'tipos_de_operacion': WarehouseOperation.TYPE_CHOICES,
        # Las bodegas y las posiciones que se pueden elegir al capturar.
        'warehouses': Warehouse.objects.filter(tenant=tenant, active=True),
        'locations':  Location.objects.filter(tenant=tenant, active=True).select_related('warehouse'),
        'profile': profile,
        'is_home': profile.is_home(),
        'users': users,
        # La barra superior llevaba el nombre de una empresa escrito a mano.
        'tenant': tenant,
        # Quien ademas administra la plataforma llega a ella por esta pestana;
        # los usuarios de plataforma que no pertenecen a ninguna empresa ni
        # siquiera pasan por aqui, tienen su propia pantalla.
        'platform_role': platform_role(request.user),
    }
    return render(request, 'warehouse/dashboard.html', context)


# ── OPERATIONS BY USER ─────────────────────────────────────────────────────────

@login_required
@require_GET
def operations_by_user(request, user_id):
    tenant = get_tenant_or_404(request) ###### 3.1. dashboard 072526 20:43
    """Filtrar operaciones creadas por un usuario específico"""
    profile = get_profile(request.user)
    if not profile.is_superadmin() and not profile.is_home() and not profile.is_manager():
        return HttpResponse(_('Permission denied.'), status=403)

    # `profile__tenant=tenant` para no confirmar la existencia de usuarios de
    # otras empresas: el pk venia sin acotar y la vista devolvia su username.
    target_user = get_object_or_404(User, pk=user_id, profile__tenant=tenant)
    # El filtro por usuario estaba comentado, asi que la vista devolvia todas
    # las operaciones del tenant sin importar a quien se le pedia filtrar.
    ops = WarehouseOperation.objects.filter(
        tenant=tenant, created_by=target_user).select_related(
        'customer', 'shipper', 'carrier', 'bundle_type', 'created_by')[:200]

    return render(request, 'warehouse/partials/operations_table.html', {
        'operations': anotar_hilos(request.user, ops),
        'is_home': profile.is_home(),
        'profile': profile,
        'filter_user': target_user.username,
    })


# ── EMAIL HELPERS ─────────────────────────────────────────────────────────────
# El envío vive ahora en warehouse/notifications.py, que además deja constancia
# de cada aviso en NotificationLog. Aquí solo quedan los alias que usan las
# plantillas y las vistas.

_build_subject  = notifications.build_subject
_get_cc_emails  = notifications.get_cc_emails


# ── LOS AVISOS DE LA PANTALLA ─────────────────────────────────────────────────
# El HTML del aviso estaba escrito entero en cada `return`, con el aspa o la
# palomita pegadas al texto. Eso obligaba a traducir tambien el simbolo y hacia
# facil que un mensaje nuevo saliera con otra clase o sin icono.


def msg_error(texto):
    """El recuadro rojo de la pantalla. El aspa la pone esto, no el mensaje."""
    return format_html('<div class="msg-error">&#10007; {}</div>', texto)


def msg_exito(texto):
    """El recuadro verde. La palomita la pone esto, no el mensaje."""
    return format_html('<div class="msg-success">&#10003; {}</div>', texto)


# ── DONDE QUEDA LA MERCANCIA ──────────────────────────────────────────────────
# Lo usan el alta y la edicion. Estaba escrito dentro del alta, y la edicion
# habria tenido que copiarlo entero -- incluido el filtro por tenant, que es lo
# que impide dejar la mercancia de una empresa apuntando a la estanteria de otra.


def bodega_del_tenant(pk_str, tenant):
    try:
        return Warehouse.objects.get(pk=int(pk_str), tenant=tenant, active=True)
    except (ValueError, TypeError, Warehouse.DoesNotExist):
        return None


def ubicacion_del_tenant(pk_str, tenant, bodega):
    try:
        ubi = Location.objects.get(pk=int(pk_str), tenant=tenant, active=True)
    except (ValueError, TypeError, Location.DoesNotExist):
        return None
    # Una posicion de otra bodega no se guarda: diria que la carga esta en un
    # pasillo que no existe en la nave que se acaba de elegir.
    if bodega and ubi.warehouse_id != bodega.pk:
        return None
    return ubi


def ubicacion_del_post(p, tenant, op_type):
    """
    La bodega y la posicion que trae un formulario, ya validadas.

    Devuelve `(None, None)` para todo tipo que no lleve ubicacion. La pantalla
    ya esconde los dos desplegables en esos tipos, pero el POST llega igual: sin
    esto, una salida podria guardarse diciendo que la mercancia sigue en el
    estante del que acaba de salir.
    """
    if op_type not in WarehouseOperation.TIPOS_CON_UBICACION:
        return None, None
    bodega = bodega_del_tenant(p.get('warehouse_id'), tenant)
    ubicacion = ubicacion_del_tenant(p.get('location_id'), tenant, bodega)
    # Si se eligio posicion pero no bodega, la bodega se deduce: son el mismo
    # dato dicho dos veces, y pedirlo dos veces solo sirve para no cuadrar.
    if ubicacion and not bodega:
        bodega = ubicacion.warehouse
    return bodega, ubicacion


def contexto_de_ubicacion(tenant, op_type):
    """Lo que necesita una plantilla para pintar los dos desplegables."""
    if op_type not in WarehouseOperation.TIPOS_CON_UBICACION:
        return {'warehouses': [], 'locations': []}
    return {
        'warehouses': Warehouse.objects.filter(tenant=tenant, active=True),
        'locations': Location.objects.filter(
            tenant=tenant, active=True).select_related('warehouse'),
    }


# ── OPERATION CREATE ──────────────────────────────────────────────────────────

def guardar_pedidos_de_entrada(op, post):
    """
    La lista de pedidos de la entrada, si el formulario la trae.

    Se reemplaza entera: es una lista corta que se edita completa en la misma
    pantalla. Con lista, `po_order` se compone de sus numeros; sin ella se
    queda como lo tecleo quien capturo, que es el caso normal de un pedido.
    """
    if 'pedidos_present' not in post:
        return
    numeros = post.getlist('pedido_numero')
    bultos_ = post.getlist('pedido_bultos')
    pesos = post.getlist('pedido_peso')
    filas = []
    for i, numero in enumerate(numeros):
        numero = (numero or '').strip()
        if not numero:
            continue
        try:
            b = int(bultos_[i]) if i < len(bultos_) and bultos_[i].strip() else None
        except ValueError:
            b = None
        try:
            p = (Decimal(pesos[i].strip()) if i < len(pesos) and pesos[i].strip()
                 else None)
        except (InvalidOperation, ValueError):
            p = None
        filas.append(PedidoDeEntrada(operation=op, numero=numero[:100], bultos=b,
                                     peso_lbs=p, orden=len(filas)))
    op.pedidos.all().delete()
    if filas:
        PedidoDeEntrada.objects.bulk_create(filas)
        op.po_order = ', '.join(f.numero for f in filas)[:200]
        op.save(update_fields=['po_order'])


@login_required
@require_POST
def operation_create(request):
    tenant = get_tenant_or_404(request) ############ Usa tenant=tenant al crear la operación 072526 20:49
    profile = get_profile(request.user)
    if not profile.can_create_operations():
        return HttpResponse(msg_error(_('Permission denied.')), status=422)

    p = request.POST
    op_type  = p.get('operation_type', '').strip()
    date_str = p.get('date', '').strip()

    # Los tipos validos salen del modelo: la lista escrita a mano aqui se
    # quedo corta en cuanto aparecieron el trasbordo y el reacomodo.
    if op_type not in dict(WarehouseOperation.TYPE_CHOICES):
        return HttpResponse(msg_error(_('Type of Operation is required.')), status=422)
    if not date_str:
        return HttpResponse(msg_error(_('Date is required.')), status=422)

    from datetime import datetime
    try:
        op_date = datetime.strptime(date_str, '%Y-%m-%d').date()
    except ValueError:
        return HttpResponse(msg_error(_('Invalid date format.')), status=422)

    def get_catalog(pk_str, category):
        # Filtra por tenant: sin eso, un pk de otra empresa se aceptaba y la
        # operacion quedaba apuntando al catalogo de un tercero — con lo que el
        # aviso de alta se le habria ido a su correo.
        try:
            return Catalog.objects.get(pk=int(pk_str), tenant=tenant,
                                       category=category, active=True)
        except (ValueError, TypeError, Catalog.DoesNotExist):
            return None

    def to_int(val):
        try: return int(val) if val and str(val).strip() else None
        except: return None

    def to_dec(val):
        try:
            from decimal import Decimal
            return Decimal(val) if val and str(val).strip() else None
        except: return None

    customer_obj = get_catalog(p.get('customer_id'), 'CUSTOMER')
    customer_manual = p.get('customer_text', '').strip() if not customer_obj else ''

    required_errors = []
    if not customer_obj and not customer_manual:
        required_errors.append(_('Customer'))
    if not p.get('shipper_id') and not p.get('shipper_text','').strip():
        required_errors.append(_('Shipper'))
    if not p.get('carrier_id') and not p.get('carrier_text','').strip():
        required_errors.append(_('Carrier'))
    if not p.get('bundle_type_id') and not p.get('bundle_type_text','').strip():
        required_errors.append(_('Bundle Type'))
    if not p.get('bundle_qty','').strip():
        required_errors.append(_('Bundle Qty'))
    if not p.get('weight_lbs','').strip() and not p.get('weight_kgs','').strip():
        required_errors.append(_('Weight (LBS or KGS)'))
    if not p.get('description','').strip():
        required_errors.append(_('Description'))

    # El pedimento se teclea en tres casillas de largo fijo, y el error que se
    # cuela tecleando de prisa es un cero de mas en el consecutivo. Se caza
    # aqui, con el mensaje que dice cuantos digitos hay, en vez de dejar que
    # siete digitos y medio acaben en un documento oficial. Las tres vacias
    # pasan sin ruido: un embarque se captura antes de que el agente aduanal
    # de el numero.
    errores_de_pedimento = pedimentos.errores_de_casillas(
        p.get('ped_aduana'), p.get('ped_patente'), p.get('ped_consecutivo'))
    if errores_de_pedimento:
        err_html = format_html(
            '<div class="msg-error" id="op-err">&#10007; {}</div>',
            ' '.join(str(e) for e in errores_de_pedimento))
        return HttpResponse(err_html, status=422)

    if required_errors:
        fields = ', '.join(required_errors)
        err_html = format_html(
            '<div class="msg-error" id="op-err" '
            'style="display:flex;align-items:flex-start;justify-content:space-between;gap:10px">'
            '<span>&#10007; {} <strong>{}</strong></span>'
            '<button type="button" onclick="this.parentElement.style.display=&#39;none&#39;" '
            'style="background:none;border:none;cursor:pointer;font-size:18px;'
            'color:var(--err-ink);padding:0 4px;flex-shrink:0;line-height:1">&#x2715;</button>'
            '</div>',
            _('Required fields missing:'), fields)
        return HttpResponse(err_html, status=422)

    shipper_obj     = get_catalog(p.get('shipper_id'),     'SHIPPER')
    carrier_obj     = get_catalog(p.get('carrier_id'),     'CARRIER')
    bundle_type_obj = get_catalog(p.get('bundle_type_id'), 'BUNDLE_TYPE')

    bodega_obj, ubicacion_obj = ubicacion_del_post(p, tenant, op_type)

    op = WarehouseOperation(
        tenant=tenant,  # <--- AGREGAR ESTA LÍNEA 072526 19:51 4.1. operation_create Al final, al crear la operación, asigna el tenant:
        date=op_date, operation_type=op_type,
        entry_dispatched=p.get('entry_dispatched', '').strip(),
        customer=customer_obj, customer_name_manual=customer_manual,
        shipper=shipper_obj,
        shipper_name_manual=p.get('shipper_text','').strip() if not shipper_obj else '',
        invoice=p.get('invoice','').strip(), po_order=p.get('po_order','').strip(),
        seal=p.get('seal','').strip(), carrier=carrier_obj,
        carrier_name_manual=p.get('carrier_text','').strip() if not carrier_obj else '',
        pro=p.get('pro','').strip(), trailer=p.get('trailer','').strip(),
        bundle_type=bundle_type_obj,
        bundle_type_manual=p.get('bundle_type_text','').strip() if not bundle_type_obj else '',
        bundle_qty=to_int(p.get('bundle_qty')),
        weight_lbs=to_dec(p.get('weight_lbs')), weight_kgs=to_dec(p.get('weight_kgs')),
        description=p.get('description','').strip(), note=p.get('note','').strip(),
        damage=bool(p.get('damage')), damage_description=p.get('damage_description','').strip(),
        created_by=request.user,
        warehouse=bodega_obj, location=ubicacion_obj,
        # NUEVOS CAMPOS
        ref_aa=p.get('ref_aa', '').strip(),
        ref_dys=p.get('ref_dys', '').strip(),
        pedimento=p.get('pedimento', '').strip(),
        # El numero por dentro. `save()` compone `pedimento` a partir de las
        # tres casillas cuando estan completas, asi que el campo de arriba
        # sigue sirviendo a quien pegue un numero suelto o importe de Excel.
        ped_aduana=pedimentos.solo_digitos(p.get('ped_aduana')),
        ped_patente=pedimentos.solo_digitos(p.get('ped_patente')),
        ped_consecutivo=pedimentos.solo_digitos(p.get('ped_consecutivo')),
        eta=parse_date_or_none(p.get('eta')),
        has_serial_numbers=bool(p.get('has_serial_numbers')),
        lleva_inspeccion=bool(p.get('lleva_inspeccion')),
    )
    op.save()
    guardar_pedidos_de_entrada(op, p)

    # Todo nace del embarque: llega la mercancia, se captura la entrada y
    # **entra sola** al reporte de impuestos. Nadie tiene que acordarse de dar
    # de alta el renglon, que es justo lo que hoy se hace a mano en el Excel.
    #
    # Si la factura llego antes que la mercancia ya hay un renglon suelto con
    # ese pedido: se enlaza en vez de crear uno nuevo, para no partir en dos la
    # historia del mismo embarque.
    # El valor de mercancia se teclea en el mismo formulario, asi que la
    # entrada puede nacer con su estimado hecho en vez de con un renglon vacio
    # que hay que volver a abrir. Se admite una suma -- `500+700`, para el
    # embarque con dos facturas -- y se guarda la cuenta, no solo el total.
    #
    # Un valor mal escrito no tumba la captura: la operacion ya esta guardada y
    # el renglon existe igual. Se queda sin valor y se teclea despues, que es
    # lo mismo que pasa cuando todavia no se sabe.
    expresion_del_valor = (p.get('valor_mercancia') or '').strip()
    valor_del_embarque = None
    if expresion_del_valor:
        try:
            valor_del_embarque = impuestos.resolver_expresion(expresion_del_valor)
        except impuestos.ExpresionInvalida:
            expresion_del_valor = ''

    # El check de «ya tenemos la factura». Se manda solo cuando el formulario
    # lo lleva: asi una pantalla que no lo tenga no borra la marca.
    factura_en_mano = (bool(p.get('tiene_factura'))
                       if 'factura_present' in p else None)

    enlazar_renglon_de_impuestos(op, request.user, valor=valor_del_embarque,
                                 expresion=expresion_del_valor,
                                 tiene_factura=factura_en_mano)

    def guess_type(name):
        ext = name.rsplit('.',1)[-1].lower() if '.' in name else ''
        if ext in ('jpg','jpeg','png','gif','webp','heic'): return 'PHOTO'
        if ext in ('mp4','mov','avi','mkv','webm'):         return 'VIDEO'
        if ext in ('pdf','doc','docx','xls','xlsx','csv'): return 'DOCUMENT'
        return 'OTHER'

    # El `tenant` no se pasaba aqui -- si en la subida digital --, asi que todo
    # documento adjuntado al crear la operacion quedaba con el campo en NULL.
    # Es lo que le paso a cinco de los nueve documentos que habia en la base.
    for f in request.FILES.getlist('photos'):
        OperationDocument.objects.create(
            tenant=tenant, operation=op, file_type=guess_type(f.name),
            file=f, original_name=f.name, uploaded_by=request.user)
    for f in request.FILES.getlist('documents'):
        OperationDocument.objects.create(
            tenant=tenant, operation=op, file_type=guess_type(f.name),
            file=f, original_name=f.name, uploaded_by=request.user)

    released_entries = []
    if op.operation_type == 'EXIT' and op.entry_dispatched:
        for eid in [x.strip() for x in op.entry_dispatched.split(',') if x.strip()]:
            try:
                entry_op = WarehouseOperation.objects.get(tenant=tenant, custom_id=eid)
                entry_op.entry_dispatched = op.custom_id
                entry_op.save(update_fields=['entry_dispatched'])
                released_entries.append(entry_op)
            except WarehouseOperation.DoesNotExist:
                pass

    send_wa = p.get('send_whatsapp') == '1'
    email_sent, email_error = notifications.notify_operation_created(
        op, triggered_by=request.user, force_whatsapp=send_wa)

    # Aviso de mercancía liberada, a los clientes de las entradas que esta salida
    # despacha. Se pasa lo que ya se envió arriba para no escribirle dos veces a
    # quien es cliente de la salida y de la entrada a la vez.
    if released_entries:
        already = notifications.email_recipients(notifications.resolve_customer(op)) if email_sent else []
        for entry_op in released_entries:
            notifications.notify_goods_released(
                entry_op, exit_op=op, triggered_by=request.user,
                already_notified=already)

    smtp_not_configured = email_error and any(
        x in str(email_error) for x in ['getaddrinfo','Connection refused','tuservidor'])
    if smtp_not_configured:
        email_sent, email_error = False, 'smtp_not_configured'

    ops = WarehouseOperation.objects.filter(tenant=tenant).select_related(
        'customer','shipper','carrier','bundle_type')
    ops = customer_ops_filter(request.user, ops)[:200]
    # Las lineas a mano de este cliente que siguen sin entrada. Si el renglon
    # de esta operacion se engancho con una de ellas, no hay nada que avisar:
    # el enlace ya ocurrio. Si no, y quedan sueltas, se enseñan -- puede que
    # una sea este mismo embarque con el pedido escrito de otra forma.
    lineas_sueltas = []
    if op.operation_type == 'ENTRY' and op.customer_id:
        enganchada = RenglonDeImpuestos.objects.filter(operation=op).exists()
        if enganchada:
            lineas_sueltas = list(
                RenglonDeImpuestos.objects
                .filter(tenant=tenant, customer=op.customer,
                        operation__isnull=True, en_la_hoja=True)
                .exclude(po_order='')
                .order_by('-created_at')[:5])

    respuesta = render(request, 'warehouse/partials/operation_success.html', {
        'operation': op, 'operations': ops,
        'email_sent': email_sent, 'email_error': email_error,
        'lineas_sueltas': lineas_sueltas,
        'has_whatsapp': bool(notifications.whatsapp_number(notifications.resolve_customer(op))),
    })
    # Una entrada nueva puede nacer ya vencida --se captura con fecha de hace un
    # mes-- y una salida libera las entradas que despacha. Las dos mueven el
    # contador de vencidas, que se pinta una vez al cargar el tablero: sin este
    # aviso sigue diciendo lo de antes hasta que alguien recargue.
    if op.operation_type == 'ENTRY' or released_entries:
        respuesta['HX-Trigger'] = 'alertas-cambiadas'
    return respuesta


# ── OPERATION DETAIL / DELETE / PDF / LABEL ───────────────────────────────────

@login_required
def operation_detail(request, pk):
    tenant = get_tenant_or_404(request) #### Usa tenant=tenant en get_object_or_404 072526 20:57
    op = get_object_or_404(WarehouseOperation, pk=pk, tenant=tenant) ##### 5.1. operation_detail 072526 20:03
    if not customer_can_access_op(request.user, op):
        return HttpResponse(_('Permission denied.'), status=403)

    # Los rotulos del detalle se arman aqui y no en la plantilla, asi que aqui
    # es donde se traducen. El valor de al lado va como esta: un numero de
    # factura o un nombre de cliente no se traducen, y el estado trae su propia
    # etiqueta -- `status_label` -- porque el valor crudo es el que se filtra.
    fields = [
        (_('Date'),             op.date.strftime('%Y-%m-%d')),
        (_('Type'),             op.get_operation_type_display()),
        (_('Custom ID'),        op.custom_id),
        (_('Status'),           op.status_label),
        (_('Customer'),         op.get_customer_display()),
        (_('Shipper'),          op.get_shipper_display()),
        (_('Entries Disp.'),    op.entry_dispatched),
        (_('Invoice'),          op.invoice), (_('PO / Order'), op.po_order),
        (_('Seal'),             op.seal),    (_('Carrier'),    op.get_carrier_display()),
        (_('PRO'),              op.pro),     (_('Trailer'),    op.trailer),
        (_('Bundle Type'),      op.get_bundle_type_display_name()),
        (_('Bundle Qty'),       op.bundle_qty),
        (_('Weight LBS'),       op.weight_lbs), (_('Weight KGS'), op.weight_kgs),
        (_('Description'),      op.description), (_('Note'), op.note),
        (_('Customer Notes'),   op.customer_notes),
        (_('Damage'),           _('⚠ YES') if op.damage else _('No')),
        (_('Email Sent'),       op.email_sent_at.strftime('%Y-%m-%d') if op.email_sent else _('Not sent')),
        (_('Created By'),       op.created_by.username if op.created_by else '—'),
        (_('REF AA'),           op.ref_aa or '—'),
        (_('DYS'),              op.ref_dys or '—'),
        (_('PEDIMENTO'),        op.pedimento or '—'),
    ]
    # Los avisos que salieron (o no) de esta operacion. Solo para el personal
    # de la empresa: ahi van los nombres de sus operadores y los motivos
    # internos, que al cliente no le corresponde ver.
    perfil = get_profile(request.user)
    avisos = enviados = sin_enviar = None
    if perfil is not None and perfil.is_operator():
        avisos, enviados, sin_enviar = avisos_de_la_operacion.avisos_de(op)
    return render(request, 'warehouse/partials/operation_detail.html', {
        'operation': op, 'fields': fields,
        'avisos': avisos, 'avisos_enviados': enviados, 'avisos_sin_enviar': sin_enviar,
        'customer_email': op.get_customer_email() or '',
        'email_subject':  _build_subject(op),
        'is_home':        is_home(request.user),
        'profile':        get_profile(request.user),
        # De que lado del hilo habla quien mira, y si esta operacion tiene con
        # quien conversar. Una operacion cuyo cliente se capturo a mano y no
        # esta en el catalogo no tiene usuarios del otro lado, asi que no se
        # ofrece el hilo en vez de ofrecer uno que nadie leeria.
        'mi_lado':        lado_en_el_hilo(request.user),
        'hay_con_quien':  notifications.resolve_customer(op) is not None,
    })


def _log_deletion(op, user, motivo=''):
    DeletionLog.objects.create(
        deleted_by=user,
        kind='OPERATION',
        custom_id=op.custom_id,
        operation_type=op.operation_type,
        operation_date=op.date,
        customer_name=op.get_customer_display(),
        description=op.description or '',
        reason=motivo,
        tenant=op.tenant,
    )


def _log_document_deletion(doc, user, motivo=''):
    """
    Deja constancia de un archivo que se saca del expediente.

    Se escribe al archivar, no al purgar: lo que le importa al administrador es
    que el archivo dejo de estar, y la purga posterior solo destruye lo que ya
    estaba fuera.
    """
    op = doc.operation
    DeletionLog.objects.create(
        deleted_by=user,
        kind='DOCUMENT',
        custom_id=op.custom_id if op else '',
        operation_date=op.date if op else None,
        customer_name=op.get_customer_display() if op else '',
        document_name=doc.digital_name or doc.original_name or '',
        description=doc.original_name or '',
        reason=motivo,
        tenant=doc.tenant,
    )


def _motivo_de(request):
    """
    El motivo del borrado, obligatorio y de una linea.

    Sin motivo la bitacora dice quien borro pero no por que, que es justo lo
    que se pregunta cuando falta un expediente.
    """
    return request.POST.get('delete_reason', '').strip()


@login_required
def operation_delete_confirm(request, pk):
    tenant = get_tenant_or_404(request)
    profile = get_profile(request.user)
    if not profile.can_delete_operations():
        return HttpResponse(_('Permission denied.'), status=403)
    if request.method != 'POST':
        return HttpResponse(status=405)

    password = request.POST.get('confirm_password', '')
    motivo   = _motivo_de(request)
    op = get_object_or_404(WarehouseOperation, pk=pk, tenant=tenant)
    ops_qs = WarehouseOperation.objects.filter(tenant=tenant).select_related(
        'customer', 'shipper', 'carrier', 'bundle_type')
    ops_qs = customer_ops_filter(request.user, ops_qs)

    def tabla(**extra):
        # El queryset se evalua aqui, despues del borrado: asi la tabla y la
        # cuenta del historico ya no incluyen la operacion que se fue.
        recientes, en_historico = acotar_operaciones(request, ops_qs)
        return render(request, 'warehouse/partials/operations_table.html', {
            'operations': anotar_hilos(request.user, recientes[:200]),
            'en_historico': en_historico,
            'is_home': is_home(request.user), 'profile': profile, **extra,
        })

    def negar(mensaje):
        return tabla(delete_error=mensaje)

    # La contrasena de borrado es ahora el control que autoriza a borrar, asi
    # que se exige siempre y sin salidas laterales. Antes, quien no la tuviera
    # configurada pasaba con su contrasena de sesion -la que ya esta escrita en
    # el navegador- y un superadmin podia usar la de cualquier manager.
    if not profile.delete_password:
        return negar(_('You have no delete password set. Ask the company '
                       'administrator for one.'))
    if not profile.check_delete_password(password):
        return negar(_('Incorrect password. Record #%(pk)s was NOT deleted.')
                     % {'pk': pk})
    if not motivo:
        return negar(_('Write the reason for the deletion.'))

    _log_deletion(op, request.user, motivo)
    op.delete()
    return tabla(delete_success=_('Record deleted successfully.'))


@login_required
def operation_pdf(request, pk):
    tenant = get_tenant_or_404(request) #### Usa tenant=tenant en get_object_or_404 072526 21:00
    op = get_object_or_404(WarehouseOperation, pk=pk, tenant=tenant) ##### 5.3. operation_pd  072526 20:09
    if not customer_can_access_op(request.user, op):
        return HttpResponse(_('Permission denied.'), status=403)
    # El documento se escribe en el idioma del cliente, no en el de quien lo
    # descarga: acaba en sus manos, y bajarlo desde la pantalla o recibirlo por
    # correo no puede dar dos documentos distintos.
    with notifications.en_el_idioma_de(notifications.resolve_customer(op)):
        pdf = generate_pdf_report(op)
    resp = HttpResponse(pdf, content_type='application/pdf')
    resp['Content-Disposition'] = f'inline; filename="{op.custom_id}.pdf"'
    return resp


@login_required
def operation_label(request, pk):
    tenant = get_tenant_or_404(request) #### Usa tenant=tenant en get_object_or_404 072526 21:00
    op = get_object_or_404(WarehouseOperation, pk=pk, tenant=tenant) ####operation_label 072526 20:10
    if not customer_can_access_op(request.user, op):
        return HttpResponse(_('Permission denied.'), status=403)
    with notifications.en_el_idioma_de(notifications.resolve_customer(op)):
        pdf = generate_label_pdf(op)
    resp = HttpResponse(pdf, content_type='application/pdf')
    resp['Content-Disposition'] = f'inline; filename="{op.custom_id}_label.pdf"'
    return resp


# Cuantas cifras lleva el consecutivo de cada archivo dentro del ZIP.
#
# Los ceros a la izquierda no son cosmetica: sin ellos el ZIP metia los archivos
# en el orden bueno pero el explorador los mostraba alfabeticos -1, 10, 11,
# 2...-, y quien abre la carpeta ve la secuencia rota. En una entrada se
# fotografia la misma pieza varias veces y de ese orden depende que la
# documentacion aduanal salga bien.
#
# El minimo es tres porque una operacion puede pasar de cien fotos, y con dos
# cifras volveria el mismo desorden a partir de la numero 100. Si alguna llegara
# a pasar de mil, el ancho crece solo.
MINIMO_DE_CIFRAS_EN_EL_ZIP = 3


def _ancho_de_numeracion(cantidad):
    return max(MINIMO_DE_CIFRAS_EN_EL_ZIP, len(str(cantidad)))


@login_required
def operation_download_all(request, pk):
    tenant = get_tenant_or_404(request) #### Usa tenant=tenant en get_object_or_404 072526 21:00
    op = get_object_or_404(WarehouseOperation, pk=pk, tenant=tenant) ##### operation_download_all 072526 20:11
    if not customer_can_access_op(request.user, op):
        return HttpResponse(_('Permission denied.'), status=403)
    # El orden va explicito ademas del `ordering` del modelo: es el que decide
    # la numeracion de los archivos dentro del ZIP, y eso no debe depender de
    # que nadie toque el Meta mas adelante.
    #
    # `orden` va primero y no se puede omitir: es la posicion puesta a mano
    # desde el panel, y sin ella el ZIP entregaria las fotos como se subieron
    # aunque alguien las hubiera reordenado -- que es justo para lo que se
    # reordenan. Este orden explicito ya se comio esa equivocacion una vez.
    docs = op.documents.order_by('orden', 'uploaded_at', 'pk')

    if not docs.exists():
        return HttpResponse(_('No files attached.'), status=404)

    # Obtener abreviatura del customer
    customer_abbr = get_customer_abbreviation(op)

    # Construir el prefijo del nombre del archivo
    # Formato: ABREV PO/ORDER INVOICE CUSTOM_ID REF_AA REF_DYS PEDIMENTO
    name_parts = [customer_abbr]

    if op.po_order:
        name_parts.append(op.po_order)
    if op.invoice:
        name_parts.append(op.invoice)
    if op.custom_id:
        name_parts.append(op.custom_id)
    if op.ref_aa:
        name_parts.append(op.ref_aa)
    if op.ref_dys:
        name_parts.append(op.ref_dys)
    if op.pedimento:
        name_parts.append(op.pedimento)

    base_name = ' '.join(name_parts).replace('/', '_')

    # Los archivos se agrupan por tipo -foto, documento, video- y no por
    # extension. Agrupar por extension partia la serie en dos en cuanto una
    # foto llegaba como .jpeg y otra como .jpg: cada grupo empezaba a contar
    # por su cuenta y aparecian dos "foto 1" distintas.
    #
    # Dentro de cada tipo se respeta el orden de subida, que es el orden en que
    # se tomaron: en una misma pieza se fotografia la serie o el lote, luego el
    # peso, luego la tabla nutrimental, y la documentacion aduanal se arma
    # siguiendo esa secuencia. El orden lo garantiza el `ordering` del modelo.
    files_by_type = {}
    for doc in docs:
        files_by_type.setdefault(doc.file_type, []).append(doc)

    buf = BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for tipo, file_list in files_by_type.items():
            ancho = _ancho_de_numeracion(len(file_list))
            for idx, doc in enumerate(file_list, 1):
                ext = os.path.splitext(doc.original_name or doc.file.name)[1].lower()
                new_filename = f"{base_name} {idx:0{ancho}d}{ext}"
                try:
                    # Se lee del storage en vez de usar `doc.file.path`: `path`
                    # no existe con R2, asi que el ZIP salia vacio en produccion
                    # y el error solo aparecia en la consola. Es el mismo fallo
                    # que dejo los correos sin adjuntos.
                    doc.file.open('rb')
                    try:
                        zf.writestr(new_filename, doc.file.read())
                    finally:
                        doc.file.close()
                except Exception as e:
                    logger.warning('No se pudo agregar al ZIP el documento %s: %s',
                                   doc.pk, e)

    buf.seek(0)
    resp = HttpResponse(buf.read(), content_type='application/zip')
    resp['Content-Disposition'] = f'attachment; filename="{base_name}.zip"'
    return resp


@login_required
@require_GET
def document_file(request, doc_pk):
    """
    Entrega un archivo del expediente, comprobando antes quien lo pide.

    Es la puerta que faltaba. Hasta ahora la pantalla enlazaba al bucket
    directamente: el enlace no llevaba credencial, el bucket estaba publicado
    para que eso funcionara, y en consecuencia cualquiera con la ruta se
    llevaba el archivo sin sesion, sin permiso y sin dejar rastro. Aqui pasa lo
    contrario de cada cosa: hay que estar dentro, hay que poder ver la
    operacion, el enlace que se entrega caduca en minutos y la apertura queda
    en el log.

    El aislamiento es el mismo que el de `operation_detail`, y a proposito: si
    alguien puede abrir la operacion puede abrir sus archivos, y si no, no. El
    tenant sale de la operacion y no del documento porque hay documentos
    antiguos con el campo en NULL —la causa esta arreglada, las filas viejas
    no—, y esos tienen que seguir abriendose.

    Un archivo en la papelera solo lo abre quien puede ver la papelera. Para
    los demas ya no existe, que es lo que significa archivarlo.
    """
    tenant = get_tenant_or_404(request)
    doc = get_object_or_404(
        OperationDocument.todos.select_related('operation'),
        pk=doc_pk, operation__tenant=tenant)

    if not customer_can_access_op(request.user, doc.operation):
        return HttpResponse(_('Permission denied.'), status=403)

    profile = get_profile(request.user)
    if doc.en_papelera and not profile.can_see_deletion_log():
        raise Http404('El documento esta archivado')

    # Hay al menos una fila en produccion con archivo registrado y sin objeto
    # en el bucket. Sin este guard el caso acabaria igual en 404 —abrir el
    # archivo revienta y el except de abajo lo convierte—, pero por un camino
    # que pasa antes por firmar y por el log: mas ruidoso y menos legible.
    if not doc.file or not doc.file.name:
        raise Http404('El documento no tiene archivo')

    descargar = request.GET.get('download') == '1'
    nombre = doc.original_name or os.path.basename(doc.file.name)

    logger.info('Documento %s (%s) abierto por %s en %s%s',
                doc.pk, doc.file.name, request.user.username, tenant.subdomain,
                ' [descarga]' if descargar else '')

    firmada = url_firmada(doc.file, descargar_como=nombre if descargar else None)
    if firmada:
        respuesta = redirect(firmada)
        # La URL firmada caduca y este enlace no, asi que el navegador no debe
        # quedarse con el redirect: al volver a entrar tiene que preguntar otra
        # vez y recibir una firma nueva.
        respuesta['Cache-Control'] = 'private, no-store'
        return respuesta

    # Sin almacen que sepa firmar —el sistema de archivos local, en desarrollo
    # y en las pruebas— el archivo sale por aqui. Es mas lento porque pasa por
    # el servidor, y es lo unico que mantiene la pantalla igual sin R2 detras.
    try:
        contenido = doc.file.open('rb')
    except Exception as e:
        logger.warning('No se pudo abrir el archivo del documento %s: %s', doc.pk, e)
        raise Http404('El archivo no esta disponible')
    return FileResponse(contenido, as_attachment=descargar, filename=nombre)


def get_customer_abbreviation(operation):
    """Obtiene la abreviatura del customer"""
    # Opción A: Desde el modelo Catalog (si agregaste el campo abbreviation)
    if operation.customer and hasattr(operation.customer, 'abbreviation') and operation.customer.abbreviation:
        return operation.customer.abbreviation.upper()

    # Opción B: Desde archivo de configuraciones (opcional)
    try:
        from .customer_abbreviations import CUSTOMER_ABBREVIATIONS
        customer_name = operation.get_customer_display()
        if customer_name in CUSTOMER_ABBREVIATIONS:
            return CUSTOMER_ABBREVIATIONS[customer_name]
    except ImportError:
        pass

    # Fallback: primeras 4 letras del nombre
    customer_name = operation.get_customer_display()
    return customer_name[:4].upper() if customer_name and customer_name != '—' else 'UNKN'


@login_required
@require_POST
def operation_send_email(request, pk):
    tenant = get_tenant_or_404(request) ######### Usa tenant=tenant en get_object_or_404 0072526 21:03
    op        = get_object_or_404(WarehouseOperation, pk=pk, tenant=tenant)##### operation_send_email  072526 20:13
    if not customer_can_access_op(request.user, op):
        return HttpResponse(msg_error(_('Permission denied.')), status=403)
    recipient = request.POST.get('recipient_email','').strip()
    subject   = request.POST.get('subject', _build_subject(op))
    message   = request.POST.get('message','')
    if not recipient:
        return HttpResponse(msg_error(_('Recipient email required.')))
    sent, error = notifications.send_manual_email(
        op, recipient, subject, message_body=message, triggered_by=request.user)
    if sent:
        return HttpResponse(msg_exito(_('Report sent to %(destinatario)s.') % {'destinatario': recipient}))
    return HttpResponse(msg_error(_('Email failed: %(error)s') % {'error': error}))


@login_required
@require_POST
def operation_send_whatsapp(request, pk):
    tenant = get_tenant_or_404(request) ######### Usa tenant=tenant en get_object_or_404 0072526 21:03
    """Send WhatsApp message for a specific operation."""
    op = get_object_or_404(WarehouseOperation, pk=pk, tenant=tenant) ##### operation_send_whatsapp 072526 20:13
    if not customer_can_access_op(request.user, op):
        return HttpResponse(_('Permission denied.'), status=403)
    sent, error = notifications.send_manual_whatsapp(op, triggered_by=request.user)
    wa = notifications.whatsapp_number(notifications.resolve_customer(op))
    if sent:
        return HttpResponse(msg_exito(_('WhatsApp sent to %(numero)s.') % {'numero': wa}))
    # Antes esta vista decía "sent" siempre que el cliente tuviera número, aunque
    # el envío hubiera reventado: el error se perdía dentro de _send_whatsapp.
    if error == 'no_number':
        return HttpResponse(msg_error(_('No WhatsApp number for this customer.')))
    if error == 'twilio_not_configured':
        return HttpResponse(msg_error(_('WhatsApp is not configured on the server.')))
    return HttpResponse(msg_error(_('WhatsApp failed: %(error)s') % {'error': error}))


# ── SEARCH ────────────────────────────────────────────────────────────────────

@login_required
@require_GET
def operations_search(request):
    """
    La tabla de Operaciones con todos sus filtros aplicados a la vez.

    Antes cada filtro iba por su cuenta -- el de usuario llamaba a
    `operations_by_user`, el de estado volvia aqui sin la busqueda -- de modo
    que elegir uno borraba en silencio los demas: quien buscaba "acme" y luego
    marcaba "In Warehouse" recibia todas las operaciones en almacen, no las de
    Acme, y el cuadro de busqueda seguia diciendo "acme". Todos entran ahora
    por la misma puerta y se acumulan.
    """
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)
    q = request.GET.get('q', '').strip()

    ops = WarehouseOperation.objects.filter(tenant=tenant).select_related(
        'customer', 'shipper', 'carrier', 'bundle_type', 'created_by',
        'tenant', 'warehouse', 'location'
    )
    ops = customer_ops_filter(request.user, ops)

    if q:
        ops = ops.filter(
            Q(custom_id__icontains=q) | Q(operation_type__icontains=q) |
            Q(customer__name__icontains=q) | Q(customer_name_manual__icontains=q) |
            Q(shipper__name__icontains=q) | Q(carrier__name__icontains=q) |
            Q(invoice__icontains=q) | Q(po_order__icontains=q) |
            Q(pro__icontains=q) | Q(trailer__icontains=q) |
            Q(description__icontains=q) | Q(date__icontains=q)
        )

    # El pk del usuario viaja en la peticion, asi que el permiso se comprueba
    # aqui y no solo al pintar el desplegable. `profile__tenant` ademas evita
    # que el pk de un usuario de otra empresa sirva de sonda.
    filtro_usuario = request.GET.get('user', '').strip()
    if filtro_usuario.isdigit() and (
            profile.is_superadmin() or profile.is_home() or profile.is_manager()):
        ops = ops.filter(created_by_id=int(filtro_usuario),
                         created_by__profile__tenant=tenant)

    # El cliente se filtra por la ficha del catalogo. Los nombres tecleados a
    # mano (`customer_name_manual`) no estan en el desplegable porque no son
    # una ficha; para esos esta el cuadro de busqueda.
    filtro_cliente = request.GET.get('customer', '').strip()
    if filtro_cliente.isdigit():
        ops = ops.filter(customer_id=int(filtro_cliente), customer__tenant=tenant)

    filtro_tipo = request.GET.get('type', '').strip().upper()
    if filtro_tipo in dict(WarehouseOperation.TYPE_CHOICES):
        ops = ops.filter(operation_type=filtro_tipo)

    filtro_bodega = request.GET.get('warehouse', '').strip()
    if filtro_bodega.isdigit():
        ops = ops.filter(warehouse_id=int(filtro_bodega), warehouse__tenant=tenant)

    # Por posicion: es a donde lleva el contador de ocupacion de la pantalla de
    # bodegas. Sin esto, ver que hay en un estante obligaba a leer la columna
    # Location de la tabla entera.
    filtro_posicion = request.GET.get('location', '').strip()
    if filtro_posicion.isdigit():
        ops = ops.filter(location_id=int(filtro_posicion), location__tenant=tenant)

    # El estado no es un campo: sale de leer `entry_dispatched`, asi que se
    # filtra en Python sobre lo que ya trajo el SQL. Solo lo tienen las
    # entradas -- una salida no esta "en almacen" ni "liberada", y la columna
    # de la tabla le pinta un guion.
    # El periodo no se aplica cuando la tabla se pide acotada a una posicion
    # (lo que hay en un estante es lo que hay, sea de cuando sea) ni a las
    # vencidas, que son justo las viejas.
    en_historico = None
    if not filtro_posicion.isdigit() and request.GET.get('aging') != '1':
        ops, en_historico = acotar_operaciones(request, ops)

    filtro_estado = request.GET.get('status', '').strip()
    ops_list = list(ops[:500])
    if filtro_estado in ('Released Goods', 'In Warehouse'):
        ops_list = [o for o in ops_list
                    if o.operation_type == 'ENTRY' and o.status == filtro_estado]

    # Vencidas: el plazo lo pone cada cliente, asi que se decide fila por fila
    # igual que el estado.
    if request.GET.get('aging') == '1':
        ops_list = [o for o in ops_list if o.alerta_permanencia]

    return render(request, 'warehouse/partials/operations_table.html',
                  {'operations': anotar_hilos(request.user, ops_list[:200]),
                   'en_historico': en_historico,
                   'search_query': q,
                   'is_home': is_home(request.user), 'profile': profile})


# ── ALERTAS DE PERMANENCIA ────────────────────────────────────────────────────
# La pregunta que la tabla no sabia contestar: que lleva demasiado tiempo
# guardado. No hay cron en el plan de Render, asi que no se calcula de noche ni
# se guarda un campo "dias": se mira cuando alguien abre la pantalla, que es
# cuando sirve de algo.


def plazo_minimo(tenant):
    """
    El plazo mas corto que se puede estar aplicando en esta empresa.

    Sirve para acotar en SQL antes de mirar fila por fila: nada anterior a ese
    plazo puede estar vencido, gane el plazo del cliente o el de la casa.
    """
    plazos = [p for p in Catalog.objects.filter(
        category='CUSTOMER', tenant=tenant, active=True,
        alert_days__isnull=False).values_list('alert_days', flat=True) if p]
    if tenant.alert_days_default:
        plazos.append(tenant.alert_days_default)
    return min(plazos) if plazos else None


def operaciones_vencidas(user, tenant):
    """
    Las entradas que llevan mas dias en bodega de los que su cliente admite.

    Dos pasos a proposito. El SQL se queda con las entradas sin liberar mas
    viejas que el plazo mas corto de la empresa --que descarta casi todo-- y el
    plazo exacto de cada cliente se aplica ya en Python, porque cada cliente
    puede tener el suyo y eso no cabe en un solo WHERE.
    """
    plazo = plazo_minimo(tenant)
    if not plazo:
        return []
    corte = timezone.now().date() - timedelta(days=plazo)
    candidatas = (WarehouseOperation.objects
                  .filter(tenant=tenant, operation_type='ENTRY', date__lte=corte)
                  .filter(Q(entry_dispatched__isnull=True) | Q(entry_dispatched=''))
                  .select_related('customer', 'tenant', 'shipper', 'carrier',
                                  'bundle_type', 'created_by', 'warehouse', 'location'))
    candidatas = customer_ops_filter(user, candidatas)
    return [op for op in candidatas.order_by('date')[:400] if op.alerta_permanencia]


def resumen_de_alertas(user, tenant):
    """
    Cuantas hay y cuantas de esas ya se pasaron del doble del plazo.

    Va al lado del contador de mensajes sin leer, y por el mismo motivo: un
    aviso metido en una fila de la tabla solo lo ve quien llega hasta esa fila.
    """
    vencidas = operaciones_vencidas(user, tenant)
    return {
        'total':   len(vencidas),
        'urgentes': sum(1 for op in vencidas if op.alerta_permanencia == 'urgente'),
    }


@login_required
@require_GET
def operations_aging(request):
    """
    La tabla acotada a la mercancia que lleva demasiado tiempo guardada.

    Es a donde lleva el contador. Se ordena por fecha ascendente --lo mas viejo
    primero-- porque el orden por defecto de la tabla, el de la fecha reciente,
    dejaria justo abajo lo que mas corre prisa.
    """
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)
    vencidas = operaciones_vencidas(request.user, tenant)
    return render(request, 'warehouse/partials/operations_table.html', {
        'operations':  anotar_hilos(request.user, vencidas[:200]),
        'is_home':     is_home(request.user),
        'profile':     profile,
        'solo_vencidas': True,
    })


# ── FREE ENTRIES ──────────────────────────────────────────────────────────────


@login_required
@require_GET
def free_entries(request):
    tenant = get_tenant_or_404(request) ##### 072526 13:00 3.3. free_entries
    customer_id = request.GET.get('customer_id','').strip()
    if not customer_id:
        return JsonResponse([], safe=False)
    try:
        cid = int(customer_id)
    except (ValueError, TypeError):
        return JsonResponse([], safe=False)
    ops = WarehouseOperation.objects.filter(
        tenant=tenant, ##### 072526 13:00 3.3. free_entries
        operation_type='ENTRY', customer_id=cid,
    ).filter(Q(entry_dispatched__isnull=True)|Q(entry_dispatched='')).order_by('-date', '-created_at', '-id')
    return JsonResponse(
        [{'custom_id': op.custom_id, 'date': str(op.date), 'po_order': op.po_order or ''} for op in ops[:100]],
        safe=False)


# ── BODEGAS Y UBICACIONES ─────────────────────────────────────────────────────

def puede_configurar_bodegas(profile):
    """
    Quien define la estructura de la bodega.

    No es el permiso del catalogo diario: dar de alta un carrier es trabajo de
    quien captura, pero decidir como se numeran los pasillos es una decision de
    la casa que luego lleva pegada cada operacion.
    """
    return profile.is_superadmin() or profile.is_home() or profile.is_manager()


def expandir_rango(texto):
    """
    Convierte "A,B,C" o "1-10" o "A, 1-3, Z" en una lista de valores.

    Es lo que hace practicable la funcion: una bodega con tres zonas, diez
    pasillos y cuatro niveles son ciento veinte posiciones, y nadie las teclea
    una por una. Los rangos solo se expanden entre numeros; con letras se
    escribe la lista, que es lo que se hace de todas formas ("A,B,C").
    """
    valores = []
    for trozo in (texto or '').replace(';', ',').split(','):
        trozo = trozo.strip()
        if not trozo:
            continue
        if '-' in trozo:
            desde, _guion, hasta = trozo.partition('-')
            desde, hasta = desde.strip(), hasta.strip()
            if desde.isdigit() and hasta.isdigit() and int(desde) <= int(hasta):
                # Se conserva el relleno de ceros: si escriben 01-12, las
                # posiciones se llaman 01..12 y ordenan bien como texto.
                ancho = len(desde) if desde.startswith('0') else 0
                for n in range(int(desde), int(hasta) + 1):
                    valores.append(str(n).zfill(ancho) if ancho else str(n))
                continue
        valores.append(trozo)
    # Sin repetidos y en el orden en que se escribieron.
    vistos, unicos = set(), []
    for v in valores:
        if v not in vistos:
            vistos.add(v)
            unicos.append(v)
    return unicos


# Cuantas posiciones puede crear una sola tanda. Un descuido al escribir los
# rangos (1-1000 en cuatro campos) son mil millones de filas; el tope convierte
# el accidente en un mensaje.
TOPE_DE_UBICACIONES = 600


def _contexto_de_bodegas(request, tenant, **extra):
    profile = get_profile(request.user)
    bodegas = (Warehouse.objects.filter(tenant=tenant)
               .annotate(num_ubicaciones=Count('locations',
                                               filter=Q(locations__active=True)))
               .order_by('code'))
    # Que hay guardado en cada posicion: las entradas que siguen sin liberar.
    # Es el mismo criterio que usa la alerta de permanencia -- `entry_dispatched`
    # vacio -- y por la misma razon: una entrada liberada ya no ocupa estante.
    guardadas = Count('operations', filter=(
        Q(operations__operation_type='ENTRY') &
        (Q(operations__entry_dispatched__isnull=True) |
         Q(operations__entry_dispatched=''))))
    ubicaciones = (Location.objects.filter(tenant=tenant)
                   .select_related('warehouse').annotate(guardadas=guardadas))
    bodega_id = request.GET.get('warehouse', '').strip()
    if bodega_id.isdigit():
        ubicaciones = ubicaciones.filter(warehouse_id=int(bodega_id))
    # Solo lo ocupado. Una bodega con seiscientas posiciones y treinta usadas
    # hace ilegible la tabla completa, que es justo cuando la pregunta "que hay
    # guardado" importa.
    solo_ocupadas = request.GET.get('ocupadas') == '1'
    if solo_ocupadas:
        ubicaciones = ubicaciones.filter(guardadas__gt=0)
    # Buscar por codigo. En el telefono es la forma normal de llegar: se esta
    # parado delante del estante y se teclea lo que dice la etiqueta, en vez de
    # bajar por una lista de cuatrocientas.
    q = request.GET.get('q', '').strip()
    if q:
        ubicaciones = ubicaciones.filter(code__icontains=q)
    contexto = {
        'bodegas': bodegas,
        'ubicaciones': ubicaciones.order_by('-guardadas', 'code')[:400] if solo_ocupadas
                       else ubicaciones[:400],
        'total_ubicaciones': ubicaciones.count(),
        'bodega_filtrada': bodega_id,
        'solo_ocupadas': solo_ocupadas,
        'q': q,
        # Cuantas posiciones estan ocupadas ahora mismo, para que la pantalla
        # pueda decirlo sin recorrer las cuatrocientas que pinta.
        'posiciones_ocupadas': ubicaciones.filter(guardadas__gt=0).count(),
        'tipos_de_ubicacion': Location.TIPOS,
        'puede_configurar': puede_configurar_bodegas(profile),
        'profile': profile,
    }
    contexto.update(extra)
    return contexto


def _plantilla_de_bodegas(request):
    """
    Cual de las dos pantallas pidio el panel de bodegas.

    Los datos son los mismos pero el marcado no puede serlo: la tabla de once
    columnas del tablero no cabe en un telefono, y en el telefono es donde de
    verdad se pregunta que hay guardado en un estante, porque quien lo pregunta
    esta parado delante. Asi que lo que cambia es la plantilla, no la vista.

    Las cuatro acciones devuelven el panel entero --dar de alta una bodega
    cambia el desplegable del generador, generar cambia el contador-- y por eso
    cada una tiene que devolver el panel de quien la llamo. El movil se anuncia
    con `movil=1`, en la direccion o en el formulario.
    """
    if request.GET.get('movil') or request.POST.get('movil'):
        return 'warehouse/partials/mobile_locations.html'
    return 'warehouse/partials/locations_panel.html'


@login_required
def locations_panel(request):
    """La pantalla de bodegas y posiciones."""
    tenant = get_tenant_or_404(request)
    # Donde tiene la empresa guardada su mercancia es cosa de la casa: al
    # cliente no se le pinta la pestana, y aqui tampoco se le contesta.
    profile = get_profile(request.user)
    if profile.is_customer():
        return HttpResponse(_('Permission denied.'), status=403)
    return render(request, _plantilla_de_bodegas(request),
                  _contexto_de_bodegas(request, tenant))


@login_required
@require_POST
def warehouse_create(request):
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)
    if not puede_configurar_bodegas(profile):
        return HttpResponse(_('Permission denied.'), status=403)

    nombre = request.POST.get('name', '').strip()
    codigo = request.POST.get('code', '').strip().upper()
    error = None
    if not nombre or not codigo:
        error = _('Name and code are required.')
    elif Warehouse.objects.filter(tenant=tenant, code=codigo).exists():
        error = _('Code "%(codigo)s" already exists.') % {'codigo': codigo}
    else:
        Warehouse.objects.create(
            tenant=tenant, name=nombre, code=codigo,
            address=request.POST.get('address', '').strip())

    exito = None if error else _('Warehouse %(codigo)s created.') % {'codigo': codigo}
    return render(request, _plantilla_de_bodegas(request),
                  _contexto_de_bodegas(request, tenant, error=error, exito=exito))


@login_required
@require_POST
def locations_generate(request):
    """
    Crea de una vez todas las posiciones que salen de cruzar los rangos.

    Las que ya existen no se tocan ni cuentan como error: repetir la generacion
    despues de anadir un pasillo es la forma natural de ampliar una bodega, y
    fallar por lo que ya estaba obligaria a acertar a la primera.
    """
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)
    if not puede_configurar_bodegas(profile):
        return HttpResponse(_('Permission denied.'), status=403)

    try:
        bodega = Warehouse.objects.get(pk=int(request.POST.get('warehouse', '')),
                                       tenant=tenant)
    except (ValueError, TypeError, Warehouse.DoesNotExist):
        return render(request, _plantilla_de_bodegas(request),
                      _contexto_de_bodegas(request, tenant,
                                           error=_('Select a warehouse first.')))

    zonas      = expandir_rango(request.POST.get('zones'))     or ['']
    pasillos   = expandir_rango(request.POST.get('aisles'))    or ['']
    estantes   = expandir_rango(request.POST.get('racks'))     or ['']
    niveles    = expandir_rango(request.POST.get('levels'))    or ['']
    posiciones = expandir_rango(request.POST.get('positions')) or ['']
    tipo = request.POST.get('kind', 'STORAGE')
    if tipo not in dict(Location.TIPOS):
        tipo = 'STORAGE'

    cuantas = len(zonas) * len(pasillos) * len(estantes) * len(niveles) * len(posiciones)
    if cuantas > TOPE_DE_UBICACIONES:
        aviso = _('That would create %(cuantas)d locations, over the limit '
                  'of %(tope)d. Split it into smaller runs.') % {
                      'cuantas': cuantas, 'tope': TOPE_DE_UBICACIONES}
        return render(request, _plantilla_de_bodegas(request),
                      _contexto_de_bodegas(request, tenant, error=aviso))
    if not any(zonas + pasillos + estantes + niveles + posiciones):
        return render(request, _plantilla_de_bodegas(request),
                      _contexto_de_bodegas(
                          request, tenant,
                          error=_('Fill at least one level '
                                  '(zone, aisle, rack...).')))

    existentes = set(Location.objects.filter(warehouse=bodega)
                     .values_list('code', flat=True))
    nuevas, codigos_nuevos = [], set()
    for z in zonas:
        for pa in pasillos:
            for e in estantes:
                for n in niveles:
                    for po in posiciones:
                        ubi = Location(tenant=tenant, warehouse=bodega,
                                       zone=z or None, aisle=pa or None,
                                       rack=e or None, level=n or None,
                                       position=po or None, kind=tipo)
                        ubi.code = ubi.componer_codigo()
                        if ubi.code in existentes or ubi.code in codigos_nuevos:
                            continue
                        codigos_nuevos.add(ubi.code)
                        nuevas.append(ubi)

    Location.objects.bulk_create(nuevas)
    repetidas = cuantas - len(nuevas)
    mensaje = _('%(cuantas)d location(s) created in %(bodega)s.') % {
        'cuantas': len(nuevas), 'bodega': bodega.code}
    if repetidas > 0:
        mensaje += ' ' + _('%(cuantas)d already existed.') % {'cuantas': repetidas}
    return render(request, _plantilla_de_bodegas(request),
                  _contexto_de_bodegas(request, tenant, exito=mensaje))


@login_required
@require_POST
def location_toggle(request, pk):
    """
    Enciende o apaga una posicion.

    No se borran: una ubicacion desactivada deja de ofrecerse al capturar pero
    las operaciones que ya apuntan a ella siguen sabiendo donde estuvo la
    mercancia. Borrarla dejaria huecos en el historial.
    """
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)
    if not puede_configurar_bodegas(profile):
        return HttpResponse(_('Permission denied.'), status=403)
    ubi = get_object_or_404(Location, pk=pk, tenant=tenant)
    ubi.active = not ubi.active
    ubi.save(update_fields=['active'])
    return render(request, _plantilla_de_bodegas(request),
                  _contexto_de_bodegas(request, tenant))


# ── DIGITAL TAB ───────────────────────────────────────────────────────────────


@login_required
def _expedientes_con_archivos(request, tenant, limite=30):
    """
    Los expedientes que tienen algo guardado, del mas reciente al mas viejo.

    La pantalla solo sabia abrir un expediente si le tecleaban el Custom ID
    completo y exacto, de modo que no habia manera de saber cuales tienen
    archivos: quien no se supiera el numero de memoria se quedaba mirando un
    recuadro vacio. Esto es el indice que faltaba.

    Cuenta solo los documentos vivos; los de la papelera no engordan el numero
    ni asoman un expediente que se quedo sin nada.
    """
    qs = customer_ops_filter(request.user, WarehouseOperation.objects.filter(tenant=tenant))
    return (qs.annotate(
                num_docs=Count('documents',
                               filter=Q(documents__deleted_at__isnull=True)))
              .filter(num_docs__gt=0)
              .order_by('-date', '-id')[:limite])


def digital_search(request):
    tenant = get_tenant_or_404(request) ##### 072526 13:07
    q  = request.GET.get('q','').strip()
    op = None
    candidatos = []
    if q:
        try:
            op = WarehouseOperation.objects.get(tenant=tenant, custom_id__iexact=q) ##### tenant=tenant 072526 13:07
            if not customer_can_access_op(request.user, op):
                op = None
        except WarehouseOperation.DoesNotExist:
            op = None

        if op is None:
            # Exacto o nada era demasiado estricto para un identificador que
            # nadie se aprende: se busca por partes y, si solo hay uno, se abre.
            parciales = customer_ops_filter(
                request.user,
                WarehouseOperation.objects.filter(tenant=tenant, custom_id__icontains=q))
            parciales = (parciales.annotate(
                            num_docs=Count('documents',
                                           filter=Q(documents__deleted_at__isnull=True)))
                         .order_by('-date', '-id')[:30])
            candidatos = list(parciales)
            if len(candidatos) == 1:
                op, candidatos = candidatos[0], []

    profile = get_profile(request.user)
    return render(request, 'warehouse/partials/digital_panel.html',
                  {'operation': op, 'query': q, 'is_home': is_home(request.user),
                   'profile': profile, 'candidatos': candidatos,
                   'con_archivos': [] if (op or q) else _expedientes_con_archivos(request, tenant)})


def _reservar_consecutivos(tenant, day, cantidad):
    """
    Aparta `cantidad` números para los documentos de hoy y devuelve cuáles son.

    El contador vive en `DocumentSequence` y solo sube. La versión anterior lo
    deducía de los documentos que había en ese momento -primero contándolos,
    luego mirando el mayor-, y las dos formas devuelven números ya usados en
    cuanto alguien borra algo: contar los reparte repetidos entre documentos
    vivos, y mirar el mayor libera el último en cuanto se borra, aunque su
    nombre ya haya salido impreso y adjunto en un correo.

    Se reserva de una sola vez para toda la subida y dentro de una transacción,
    con la fila bloqueada donde el motor lo permite. Sin eso, dos operadores
    subiendo a la vez el mismo día leen el mismo valor y se llevan los mismos
    números.
    """
    if cantidad <= 0:
        return []

    with transaction.atomic():
        fila, recien_creada = DocumentSequence.objects.get_or_create(
            tenant=tenant, day=day)

        # SQLite no sabe bloquear filas y Django protesta si se le pide; en
        # local da igual, porque serializa las escrituras de todas formas.
        if connection.features.has_select_for_update:
            fila = (DocumentSequence.objects.select_for_update()
                    .get(pk=fila.pk))

        # El puente con los expedientes anteriores va DESPUES de coger el
        # bloqueo, y no antes.
        #
        # Estaba antes, y el `select_for_update` vuelve a traer la fila de la
        # base: se llevaba por delante el valor recien sembrado, que todavia no
        # estaba guardado. En SQLite no se notaba --no hay bloqueo, asi que la
        # fila no se relee-- y en PostgreSQL la siembra no servia de nada: la
        # primera subida del dia volvia a empezar en uno y repetia un nombre que
        # ya habia salido impreso y adjunto en un correo, que es justo lo que
        # este contador existe para evitar.
        if recien_creada:
            fila.last_value = _mayor_consecutivo_ya_usado(tenant, day)

        primero = fila.last_value + 1
        fila.last_value += cantidad
        fila.save(update_fields=['last_value'])

    return list(range(primero, primero + cantidad))


def _mayor_consecutivo_ya_usado(tenant, day):
    """
    El número más alto que aparece en los `DDMMAA-N` que ya existen ese día.

    Solo se usa para sembrar el contador la primera vez. Los nombres con otra
    forma se ignoran: en su día se pudieron cargar a mano.

    Cuenta tambien los documentos que estan en la papelera -de ahi `todos`-:
    un nombre que ya salio impreso o adjunto en un correo no puede volver a
    asignarse porque el archivo se haya archivado, y menos aun cuando ese
    archivo puede restaurarse.
    """
    nombres = OperationDocument.todos.filter(
        tenant=tenant, digital_name__startswith=f'{day}-'
    ).values_list('digital_name', flat=True)

    mayor = 0
    for nombre in nombres:
        sufijo = (nombre or '').split('-', 1)[-1]
        if sufijo.isdigit():
            mayor = max(mayor, int(sufijo))
    return mayor


@login_required
@require_POST
def digital_upload(request, pk):
    tenant = get_tenant_or_404(request) ######### Usa tenant=tenant al crear el documento 072526 20:51
    op = get_object_or_404(WarehouseOperation, pk=pk, tenant=tenant)
    if not customer_can_access_op(request.user, op):
        return HttpResponse(_('Permission denied.'), status=403)

    uploaded = guardar_en_expediente(op, request.FILES.getlist('files'),
                                     request.user)

    profile = get_profile(request.user)
    # No se le avisa al cliente de los archivos que él mismo acaba de subir.
    if uploaded and not profile.is_customer():
        notifications.notify_documents_added(op, uploaded, triggered_by=request.user)
    return render(request, 'warehouse/partials/digital_panel.html', {
        'operation': op, 'query': op.custom_id,
        'is_home': is_home(request.user),
        'profile': profile,
        'upload_success': _('%(cuantos)s file(s) uploaded.') % {'cuantos': len(uploaded)},
    })

def tipo_de_archivo(nombre):
    """De que clase es un archivo, por su extension."""
    ext = nombre.rsplit('.', 1)[-1].lower() if '.' in nombre else ''
    if ext in ('jpg', 'jpeg', 'png', 'gif', 'webp', 'heic'):
        return 'PHOTO'
    if ext in ('mp4', 'mov', 'avi', 'mkv', 'webm'):
        return 'VIDEO'
    if ext in ('pdf', 'doc', 'docx', 'xls', 'xlsx', 'csv'):
        return 'DOCUMENT'
    return 'OTHER'


def guardar_en_expediente(op, archivos, user, mensaje=None):
    """
    Mete archivos en el expediente digital de una operacion.

    Es el mismo camino para lo que se sube por el panel Digital y para lo que
    se adjunta en el hilo, y eso es lo importante: un adjunto del chat no es
    otra cosa, es un documento del expediente que ademas sabe por que mensaje
    entro. Si fueran dos caminos, el ZIP y los correos tendrian que aprender el
    segundo, y el dia que se olvidaran de hacerlo el archivo estaria en la
    conversacion pero no en el expediente.

    Las posiciones arrancan donde acaba lo que ya hay: un archivo nuevo va al
    final del expediente, no al principio.

    Que cada uno de la misma tanda avance una posicion no llega a notarse: con
    todos en la misma, el desempate por fecha de subida los deja en el mismo
    sitio. Se hace igual porque dos archivos en la posicion 5 es una mentira
    que alguien acabara leyendo, y porque asi el orden no depende de una
    segunda regla.
    """
    from datetime import date as date_cls

    archivos = list(archivos)
    if not archivos:
        return []

    hoy = date_cls.today().strftime('%d%m%y')
    consecutivos = _reservar_consecutivos(op.tenant, hoy, len(archivos))
    posicion = _siguiente_orden(op)

    guardados = []
    for f, consecutivo in zip(archivos, consecutivos):
        doc = OperationDocument.objects.create(
            tenant=op.tenant,
            operation=op,
            file_type=tipo_de_archivo(f.name),
            file=f,
            original_name=f.name,
            digital_name='%s-%s' % (hoy, consecutivo),
            uploaded_by=user,
            orden=posicion,
            mensaje=mensaje,
        )
        posicion += 1
        guardados.append(doc)
    return guardados


def _siguiente_orden(op):
    """
    La posicion que le toca al proximo archivo de este expediente.

    Hace falta porque un expediente ya reordenado tiene posiciones 1..N, y un
    archivo nuevo con la posicion en cero se colaria **al principio** de la
    secuencia en vez de al final. Lo que se sube despues va despues.
    """
    mayor = op.documents.aggregate(m=Max('orden'))['m'] or 0
    return mayor + 1


def _renumerar_expediente(docs):
    """
    Deja las posiciones en 1..N siguiendo el orden de la lista que se le pasa.

    Renumerar entero -y no solo los dos que se intercambian- es lo que arregla
    de una vez los expedientes viejos, donde todos los documentos valen cero y
    el orden lo lleva la fecha de subida. Solo escribe los que cambian.
    """
    for posicion, doc in enumerate(docs, 1):
        if doc.orden != posicion:
            doc.orden = posicion
            doc.save(update_fields=['orden'])


@login_required
@require_POST
def digital_reorder(request, doc_pk):
    """
    Sube o baja un archivo una posicion dentro de su expediente.

    El orden de las fotos es informacion: en una entrada se fotografia la misma
    pieza varias veces -la serie o el lote, el peso, la tabla nutrimental- y la
    documentacion aduanal se arma siguiendo esa secuencia. El orden de subida
    la conserva cuando las fotos se toman y se suben una a una desde el movil,
    pero no cuando el operador las selecciona de un tiron desde la PC: ahi el
    navegador las manda como le parece y la secuencia nace mal. Hasta ahora la
    unica salida era borrarlas y volver a subirlas.

    Mueve de uno en uno a proposito. Arrastrar seria mas comodo con muchas
    fotos, pero necesita JavaScript que hay que probar en el movil, que es
    donde mas se usa esta pantalla; esto funciona en los dos sitios y no puede
    dejar el expediente a medias.

    Quien puede subir archivos puede ordenarlos: mismo criterio que
    `digital_upload`, para que no haya que explicar dos reglas distintas sobre
    la misma pantalla.
    """
    tenant = get_tenant_or_404(request)
    doc = get_object_or_404(OperationDocument.objects.select_related('operation'),
                            pk=doc_pk, operation__tenant=tenant)
    op = doc.operation
    if not customer_can_access_op(request.user, op):
        return HttpResponse(_('Permission denied.'), status=403)

    direccion = request.POST.get('direccion')
    documentos = list(op.documents.all())
    posiciones = [d.pk for d in documentos]
    # Segunda red: el manager de arriba ya deja fuera lo archivado, y esto lo
    # vuelve a cerrar desde otro lado. Se comprobo cambiando el manager por el
    # que si ve la papelera: el 404 sigue saliendo, por aqui.
    if doc.pk not in posiciones:
        raise Http404('El documento no esta en el expediente')

    actual = posiciones.index(doc.pk)
    destino = actual - 1 if direccion == 'arriba' else actual + 1

    if 0 <= destino < len(documentos):
        documentos[actual], documentos[destino] = documentos[destino], documentos[actual]
        _renumerar_expediente(documentos)
    # Fuera de rango no es un error: es el primero al que le dan a subir. La
    # pantalla se devuelve igual, sin tocar nada.

    op.refresh_from_db()
    return _panel_digital(request, op, get_profile(request.user))


def _delete_stored_file(doc):
    """
    Borra el archivo del storage, sea local o R2.

    La version anterior hacia `os.path.exists(doc.file.path)`, y `path` **no
    existe cuando los archivos viven en R2**: lanza NotImplementedError. En
    `digital_delete_file` un `except: pass` se lo tragaba y el objeto quedaba
    huerfano en el bucket — accesible todavia por su URL publica, porque el
    dominio de R2 sirve los archivos sin pedir credenciales. En
    `digital_delete_multiple` era peor: la excepcion saltaba antes del
    `doc.delete()`, asi que el borrado multiple no borraba nada y reportaba
    error. `FieldFile.delete()` habla con el storage que este configurado.
    """
    if not doc.file:
        return True, None
    try:
        doc.file.delete(save=False)
        return True, None
    except Exception as e:
        logger.warning('No se pudo borrar del storage el archivo del documento %s: %s',
                       doc.pk, e)
        return False, str(e)


def _panel_digital(request, op, profile, status=200, **extra):
    contexto = {
        'operation': op,
        'query': op.custom_id if op else '',
        'is_home': profile.is_home(),
        'profile': profile,
    }
    contexto.update(extra)
    return render(request, 'warehouse/partials/digital_panel.html', contexto,
                  status=status)


def _rechazo_de_borrado(request, op, profile, motivo_del_rechazo):
    """
    Un borrado que no se hizo, con su porque y con un 400.

    El estado importa: la pantalla pintaba el panel devuelto y avisaba "archivo
    enviado a la papelera" pasara lo que pasara, porque un rechazo llegaba con
    el mismo 200 que un exito. Quien tecleaba mal la contrasena -o no la tenia
    configurada, que era el caso mas frecuente- se quedaba con el aviso de que
    todo habia ido bien y el archivo intacto en el expediente.
    """
    return _panel_digital(request, op, profile, status=400,
                          upload_error=motivo_del_rechazo)


@login_required
@require_POST
def digital_delete_file(request, doc_pk):
    """
    Saca un archivo del expediente y lo manda a la papelera.

    No destruye nada: el objeto sigue en R2 y el registro sigue en la base con
    la marca de quien lo quito y por que. Un archivo del expediente ya salio
    impreso y adjunto en un correo, de modo que quitarlo de la vista y
    destruirlo son dos decisiones distintas y de dos personas distintas.
    """
    tenant = get_tenant_or_404(request)
    profile = get_profile(request.user)
    if not profile.can_delete_documents():
        return HttpResponse(_('Permission denied.'), status=403)

    doc = get_object_or_404(OperationDocument.todos, pk=doc_pk, tenant=tenant)
    op = doc.operation
    password = request.POST.get('confirm_password', '')
    motivo   = _motivo_de(request)

    if not profile.delete_password:
        return _rechazo_de_borrado(
            request, op, profile,
            _('You have no delete password set. Ask an administrator for one: '
              'it is assigned in the Users tab.'))
    if not profile.check_delete_password(password):
        return _rechazo_de_borrado(
            request, op, profile,
            _('Wrong delete password. The file was not deleted.'))
    if not motivo:
        return _rechazo_de_borrado(
            request, op, profile, _('Write the reason for the deletion.'))

    if not doc.en_papelera:
        doc.archivar(request.user, motivo)
        _log_document_deletion(doc, request.user, motivo)

    return _panel_digital(request, op, profile,
                          upload_success=_('File sent to the trash.'))


@login_required
@require_POST
def digital_delete_multiple(request):
    """
    Lo mismo para varios archivos de una vez.
    """
    tenant = get_tenant_or_404(request)
    profile = get_profile(request.user)
    if not profile.can_delete_documents():
        return HttpResponse(_('Permission denied.'), status=403)

    ids_str = request.POST.get('ids', '').strip()
    if not ids_str:
        return HttpResponse(msg_error(_('No files were selected.')))

    doc_ids = [int(x.strip()) for x in ids_str.split(',') if x.strip().isdigit()]
    if not doc_ids:
        return HttpResponse(msg_error(_('Invalid IDs.')))

    docs = list(OperationDocument.todos.filter(pk__in=doc_ids, tenant=tenant))
    if not docs:
        return HttpResponse(msg_error(_('None of the selected files exist.')))

    op = docs[0].operation
    password = request.POST.get('confirm_password', '')
    motivo   = _motivo_de(request)

    if not profile.delete_password:
        return _rechazo_de_borrado(
            request, op, profile,
            _('You have no delete password set. Ask an administrator for one: '
              'it is assigned in the Users tab.'))
    if not profile.check_delete_password(password):
        return _rechazo_de_borrado(
            request, op, profile,
            _('Wrong delete password.'))
    if not motivo:
        return _rechazo_de_borrado(
            request, op, profile, _('Write the reason for the deletion.'))

    archivados = 0
    for doc in docs:
        if doc.en_papelera:
            continue
        doc.archivar(request.user, motivo)
        _log_document_deletion(doc, request.user, motivo)
        archivados += 1

    return _panel_digital(
        request, op, profile,
        upload_success=_('%(cuantos)d file(s) sent to the trash.')
                       % {'cuantos': archivados})


# ── PAPELERA Y BITACORA DE BORRADOS ───────────────────────────────────────────
# Lo que sustituye al permiso denegado es el rastro: quien borra deja constancia
# de que se llevo y por que, y lo que se lleva de un expediente se puede
# devolver. Las dos pantallas viven en la misma pestana.

def _contexto_papelera(request, tenant, profile, **extra):
    archivados = (OperationDocument.todos
                  .filter(tenant=tenant, deleted_at__isnull=False)
                  .select_related('operation', 'deleted_by')
                  .order_by('-deleted_at')[:200])
    registros = (DeletionLog.objects
                 .filter(tenant=tenant)
                 .select_related('deleted_by')[:200])
    contexto = {
        'archivados': archivados,
        'deletion_logs': registros,
        'profile': profile,
        'tenant': tenant,
    }
    contexto.update(extra)
    return contexto


@login_required
def deletion_log(request):
    """
    La bitacora de borrados y la papelera, juntas.

    Hasta ahora `DeletionLog` solo se leia desde el admin de Django siendo
    superusuario, que es justo el acceso que el proyecto esta retirando.
    """
    tenant = get_tenant_or_404(request)
    profile = get_profile(request.user)
    if not profile.can_see_deletion_log():
        return HttpResponse(_('Permission denied.'), status=403)
    return render(request, 'warehouse/partials/deletion_log.html',
                  _contexto_papelera(request, tenant, profile))


@login_required
@require_POST
def document_restore(request, doc_pk):
    tenant = get_tenant_or_404(request)
    profile = get_profile(request.user)
    if not profile.can_see_deletion_log():
        return HttpResponse(_('Permission denied.'), status=403)

    doc = get_object_or_404(OperationDocument.todos, pk=doc_pk, tenant=tenant)
    doc.restaurar()
    return render(request, 'warehouse/partials/deletion_log.html',
                  _contexto_papelera(request, tenant, profile,
                                     aviso='✓ %s volvio al expediente.'
                                           % (doc.digital_name or doc.original_name)))


@login_required
@require_POST
def document_purge(request, doc_pk):
    """
    Destruye de verdad un archivo que ya estaba en la papelera.

    Es lo unico irreversible de esta pantalla, asi que se queda en el
    administrador de la empresa y exige su contrasena de borrado.
    """
    tenant = get_tenant_or_404(request)
    profile = get_profile(request.user)
    if not profile.can_purge_documents():
        return HttpResponse(_('Permission denied.'), status=403)

    doc = get_object_or_404(OperationDocument.todos, pk=doc_pk, tenant=tenant)
    if not doc.en_papelera:
        return render(request, 'warehouse/partials/deletion_log.html',
                      _contexto_papelera(request, tenant, profile,
                                         aviso='⚠ Ese archivo sigue en el expediente.'))

    if not profile.check_delete_password(request.POST.get('confirm_password', '')):
        return render(request, 'warehouse/partials/deletion_log.html',
                      _contexto_papelera(request, tenant, profile,
                                         aviso='❌ Contrasena de eliminacion incorrecta.'))

    nombre = doc.digital_name or doc.original_name
    _delete_stored_file(doc)
    doc.delete()
    return render(request, 'warehouse/partials/deletion_log.html',
                  _contexto_papelera(request, tenant, profile,
                                     aviso='✓ %s se destruyo definitivamente.' % nombre))


# ── REPORT GENERATOR ──────────────────────────────────────────────────────────

@login_required
def report_generator(request):
    tenant    = get_tenant_or_404(request)
    customers = Catalog.objects.filter(category='CUSTOMER', active=True, tenant=tenant).order_by('name')
    profile   = get_profile(request.user)

    # Quien puede filtrar por autor es el mismo trio que en la pantalla de
    # Operaciones. Antes el manager veia el desplegable -- la plantilla se lo
    # pintaba -- pero la vista solo le metia dentro su propio nombre, asi que
    # tenia un filtro de un solo valor que no filtraba nada.
    puede_filtrar_por_autor = (profile.is_superadmin() or profile.is_home()
                               or profile.is_manager())
    if puede_filtrar_por_autor:
        users = User.objects.filter(is_active=True, profile__tenant=tenant).order_by('username')
    else:
        users = User.objects.filter(pk=request.user.pk)

    # A un cliente no se le pregunta de que cliente quiere el informe: solo hay
    # uno posible, el suyo, y `customer_ops_filter` ya acota lo que ve. La lista
    # se vacia para que la pantalla no le pinte el bloque.
    if profile.is_customer():
        customers = customers.none()

    results  = None
    filters  = {}
    error    = None

    if request.GET.get('search'):
        all_customers  = request.GET.get('all_customers', '')
        customer_ids   = request.GET.getlist('customer_ids')
        created_by_id  = request.GET.get('created_by', '').strip()

        # Elegir cliente es obligatorio porque un informe de todo el almacen
        # mandado por correo al cliente equivocado es un accidente caro. Al
        # cliente no se le exige: no tiene entre que elegir.
        if not customer_ids and not all_customers and not profile.is_customer():
            error = _('Please select at least one customer, or choose All Customers.')
        else:
            ####ops = WarehouseOperation.objects.select_related(
            ops = WarehouseOperation.objects.filter(tenant=tenant).select_related(   ######072526 13:13  En report_generator, la consulta base debe ser:
                'customer', 'shipper', 'carrier', 'bundle_type', 'created_by').all()
            ops = customer_ops_filter(request.user, ops)

            date_from    = request.GET.get('date_from', '').strip()
            date_to      = request.GET.get('date_to', '').strip()
            op_type      = request.GET.get('op_type', '').strip()
            undispatched = request.GET.get('undispatched', '')
            status_f     = request.GET.get('status_filter', '').strip()

            # El pk viaja en la peticion, asi que el permiso se comprueba aqui
            # y no solo al pintar el desplegable.
            if created_by_id.isdigit() and puede_filtrar_por_autor:
                ops = ops.filter(created_by_id=int(created_by_id),
                                 created_by__profile__tenant=tenant)
                filters['created_by_id'] = created_by_id
                try:
                    creator = User.objects.get(pk=int(created_by_id), profile__tenant=tenant)
                    filters['created_by_name'] = creator.username
                except User.DoesNotExist:
                    pass

            if all_customers:
                filters['all_customers'] = True
                filters['customer_label'] = 'All Customers'
                filters['customer_ids_list'] = []
            elif customer_ids:
                cid_ints = [int(x) for x in customer_ids if x.isdigit()]
                ops = ops.filter(customer_id__in=cid_ints)
                filters['customer_ids_list'] = customer_ids
                names = list(Catalog.objects.filter(pk__in=cid_ints, tenant=tenant).values_list('name', flat=True))
                filters['customer_label'] = ', '.join(names)
                if cid_ints:
                    filters['customer_id'] = str(cid_ints[0])

            if date_from:
                ops = ops.filter(date__gte=date_from); filters['date_from'] = date_from
            if date_to:
                ops = ops.filter(date__lte=date_to);   filters['date_to']   = date_to
            if op_type in dict(WarehouseOperation.TYPE_CHOICES):
                ops = ops.filter(operation_type=op_type); filters['op_type'] = op_type
            if undispatched == '1':
                ops = ops.filter(operation_type='ENTRY').filter(
                    Q(entry_dispatched__isnull=True) | Q(entry_dispatched=''))
                filters['undispatched'] = True
            if status_f:
                filters['status_filter'] = status_f

            # El estado no es un campo: sale de leer `entry_dispatched`. Y solo
            # lo tienen las entradas -- a una salida la tabla le pinta un guion
            # en esa columna, de modo que no puede colarse en ninguno de los dos
            # estados. Es el mismo criterio que la pantalla de Operaciones.
            results_list = list(ops.order_by('-date', '-created_at', '-id')[:500])
            if status_f in ('Released Goods', 'In Warehouse'):
                results_list = [o for o in results_list
                                if o.operation_type == 'ENTRY' and o.status == status_f]
            results = results_list

    return render(request, 'warehouse/partials/report_generator.html', {
        'customers': customers,
        'tipos_de_operacion': WarehouseOperation.TYPE_CHOICES,
        'results': results,
        'filters': filters,
        'is_home': is_home(request.user),
        'error': error,
        'profile': profile,
        'users': users,
    })


@login_required
def report_generator_pdf(request):
    from .utils import generate_operations_report_pdf
    tenant = get_tenant_or_404(request)
    ops_ids = request.GET.get('ids','').split(',')
    ops = WarehouseOperation.objects.filter(pk__in=[i for i in ops_ids if i], tenant=tenant).select_related(
        'customer','shipper','carrier','bundle_type', 'created_by')
    ops = customer_ops_filter(request.user, ops)
    title   = request.GET.get('title', '').strip() or None
    pdf     = generate_operations_report_pdf(list(ops), title)
    resp    = HttpResponse(pdf, content_type='application/pdf')
    resp['Content-Disposition'] = f'inline; filename="report.pdf"'
    return resp


@login_required
@require_POST
def report_generator_email(request):
    from .utils import generate_operations_report_pdf
    tenant           = get_tenant_or_404(request)
    ids_raw          = request.POST.get('ids', '').strip().rstrip(',')
    title            = request.POST.get('title', '').strip()
    extra_emails_str = request.POST.get('extra_emails', '').strip()
    customer_id      = request.POST.get('customer_id', '').strip()
    all_customers    = request.POST.get('all_customers', '') == '1'

    pk_list = []
    for i in ids_raw.split(','):
        i = i.strip()
        if i.isdigit():
            pk_list.append(int(i))

    if not pk_list:
        return HttpResponse(msg_error(_('No records selected.')))

    ops = WarehouseOperation.objects.filter(pk__in=pk_list, tenant=tenant).select_related(
        'customer', 'shipper', 'carrier', 'bundle_type', 'created_by').order_by('-date', '-created_at', '-id')
    ops = customer_ops_filter(request.user, ops)
    ops_list = list(ops)

    if not ops_list:
        return HttpResponse(msg_error(_('No records found.')))

    recipients = []

    if not all_customers and customer_id and customer_id.isdigit():
        try:
            cat = Catalog.objects.get(pk=int(customer_id), tenant=tenant)
            if cat.contact_email:
                for addr in cat.contact_email.split(','):
                    addr = addr.strip()
                    if addr and addr not in recipients:
                        recipients.append(addr)
        except (Catalog.DoesNotExist, ValueError):
            pass

    if extra_emails_str:
        for em in extra_emails_str.split(','):
            em = em.strip()
            if em and em not in recipients:
                recipients.append(em)

    if (all_customers or (customer_id and ',' in customer_id)) and not recipients:
        return HttpResponse(msg_error(_('With several customers you must type at least one address in the "Email address" field.')))

    if not recipients:
        return HttpResponse(msg_error(_('There are no recipients. Type an address in the field above.')))

    # El documento y el correo que lo lleva se escriben en el idioma de quien
    # los recibe. Si el informe es de un solo cliente, es el suyo; si abarca
    # varios, no hay un idioma que mande y se queda el de quien lo envia.
    destinatario = None
    if not all_customers and customer_id and customer_id.isdigit():
        destinatario = Catalog.objects.filter(pk=int(customer_id), tenant=tenant).first()
    idioma = (notifications.en_el_idioma_de(destinatario) if destinatario
              else contextlib.nullcontext())

    try:
        generado = timezone.localtime(timezone.now()).strftime('%Y-%m-%d %H:%M')
        with idioma:
            titulo = title or _('Operations Report')
            pdf = generate_operations_report_pdf(ops_list, titulo)
            cuerpo = _('Attached is the operations report you requested.') + '\n\n'
            cuerpo += _('Records included: %(n)s') % {'n': len(ops_list)} + '\n'
            cuerpo += _('Generated on: %(fecha)s (Central Time)') % {'fecha': generado} + '\n\n'
            cuerpo += _('Kind regards,') + '\n' + tenant.name
        de, responder = notifications.remitente_de(tenant)
        email = EmailMessage(
            subject=titulo,
            body=cuerpo,
            to=recipients,
            cc=_get_cc_emails(tenant),
            from_email=de,
            reply_to=responder,
        )
        email.attach('report.pdf', pdf, 'application/pdf')
        notifications.enviar_y_registrar(
            email, 'OPERATIONS_REPORT', tenant=tenant, customer=destinatario,
            triggered_by=request.user)
        return HttpResponse(
            msg_exito(_('Report with %(n)s record(s) sent to %(destinatarios)s.')
                      % {'n': len(ops_list), 'destinatarios': ', '.join(recipients)})
        )
    except Exception as e:
        return HttpResponse(msg_error(_('Could not send: %(error)s') % {'error': e}))


# ── CATALOG ───────────────────────────────────────────────────────────────────

def _catalog_scope(request, default='operational'):
    """
    Cual de las dos pantallas del catalogo pidio esto.

    Va en el formulario porque no siempre se puede deducir: la importacion por
    Excel trae categorias mezcladas y la vista tiene que saber que tabla
    refrescar. Un valor desconocido cae en la operativa, que es la de menos
    permiso.
    """
    scope = (request.POST.get('scope') or request.GET.get('scope') or '').strip()
    return scope if scope in CATALOG_SCOPES else default


def _catalog_entries(tenant, scope):
    """
    Las entradas del catalogo de una pantalla.

    A los clientes se les cuenta ademas cuantas personas tienen dadas de alta.
    Es la pregunta que no se podia responder sin ir a la pestana Users y leerla
    entera: un cliente con cero usuarios no puede entrar al sistema, y hasta
    ahora eso solo se descubria cuando el cliente llamaba.
    """
    entradas = Catalog.objects.filter(
        active=True, tenant=tenant, category__in=CATALOG_SCOPES[scope]
    ).order_by('category', 'name')
    if scope == 'customers':
        entradas = entradas.annotate(
            usuarios=Count('userprofile',
                           filter=Q(userprofile__role='customer'), distinct=True))
    return entradas


def _catalog_table_id(scope):
    """El id del contenedor que HTMX reemplaza. Uno por pantalla, porque las
    dos tablas conviven en la misma pagina."""
    return 'customer-table' if scope == 'customers' else 'catalog-table'


def _catalog_table_context(request, tenant, scope, **extra):
    profile = get_profile(request.user)
    contexto = {
        'catalog_entries': _catalog_entries(tenant, scope),
        'scope': scope,
        'table_id': _catalog_table_id(scope),
        # Manager y staff ven la pantalla de clientes para consultarla; los
        # botones de alta, edicion y baja solo se pintan a quien puede usarlos.
        'can_edit': profile.can_edit_catalog(CATALOG_SCOPES[scope][0]),
        # Dar acceso es repartir una llave, asi que va por el permiso de
        # usuarios y no por el del catalogo: son dos cosas distintas y la
        # segunda la tiene mas gente.
        'puede_dar_acceso': scope == 'customers' and profile.can_manage_users(),
    }
    contexto.update(extra)
    return contexto


@login_required
@require_POST
def catalog_create(request):
    tenant = get_tenant_or_404(request) ###### Usa tenant=tenant al crear el catálogo 072526 20:52
    profile = get_profile(request.user)
    if profile.is_customer():
        return HttpResponse(_('Permission denied.'), status=403)
    p = request.POST
    category = p.get('category','').strip()
    name     = p.get('name','').strip()
    if not category or not name:
        return HttpResponse(msg_error(_('Category and Name are required.')))
    # La categoría llega de un desplegable del formulario, así que quitarle la
    # opción a quien no debe verla no basta: el POST se manda igual. Dar de alta
    # un cliente queda reservado al administrador de la empresa.
    if not profile.can_edit_catalog(category):
        return HttpResponse(
            msg_error(_('Only an administrator can create customers.')),
            status=403)
    # El plazo de permanencia se pregunta ya en el alta: es una condicion del
    # cliente, no un ajuste que se vaya a recordar despues. Vacio significa "el
    # de la empresa", asi que se guarda NULL y no un cero, que avisaria de todo
    # desde el primer dia. En las demas categorias el formulario ni lo pinta.
    dias = p.get('alert_days', '').strip()
    plazo = int(dias) if category == 'CUSTOMER' and dias.isdigit() and int(dias) > 0 else None

    # En que idioma se le escribe. Vale para clientes y para nadie mas: en las
    # otras categorias el formulario ni lo pinta.
    idioma = p.get('language', '').strip()
    if category != 'CUSTOMER' or idioma not in dict(Catalog.LANGUAGE_CHOICES):
        idioma = ''

    entry = Catalog.objects.create(
        tenant=tenant,  # <--- AGREGAR ESTA LÍNEA 4.3. catalog_create 072526 19:57
        category=category, name=name,
        alert_days=plazo, language=idioma,
        # Los dos formularios que llegan aquí -el del escritorio y el del móvil-
        # pintan la abreviatura y el operador la escribe, pero el alta no la
        # guardaba: se perdía sin avisar y solo se podía poner volviendo a
        # editar el registro. Se guarda None en vez de cadena vacía para que
        # coincida con lo que hace el alta de cliente con usuario.
        abbreviation=p.get('abbreviation','').strip().upper() or None,
        contact_email=p.get('contact_email','').strip(),
        phone=p.get('phone','').strip(),
        address=p.get('address','').strip(),
        notes=p.get('notes','').strip(),
        whatsapp=p.get('whatsapp','').strip(),
    )
    # La tabla que se refresca es la de la pantalla a la que pertenece lo que
    # se acaba de crear, no siempre la misma.
    scope = catalog_scope_of(category)
    table_html = render_to_string(
        'warehouse/partials/catalog_table.html',
        _catalog_table_context(request, tenant, scope), request=request)
    aviso = msg_exito(_('%(nombre)s (%(categoria)s) saved.')
                      % {'nombre': entry.name,
                         'categoria': entry.get_category_display()})
    return HttpResponse(
        f'{aviso}'
        f'<div id="{_catalog_table_id(scope)}" hx-swap-oob="innerHTML">{table_html}</div>'
    )


@login_required
def catalog_edit(request, pk):
    tenant = get_tenant_or_404(request) #### Usa tenant=tenant en get_object_or_404 072526 20:55
    profile = get_profile(request.user)
    if profile.is_customer():
        return HttpResponse(_('Permission denied.'), status=403)
    entry = get_object_or_404(Catalog, pk=pk, tenant=tenant) #### 4.4. catalog_edit Verificar que el catálogo pertenece al tenant:
    # La categoría no se puede cambiar desde aquí, así que la que manda es la
    # que ya tiene la entrada.
    if not profile.can_edit_catalog(entry.category):
        return HttpResponse(_('Permission denied.'), status=403)
    if request.method == 'POST':
        p = request.POST
        entry.name          = p.get('name', entry.name).strip()
        entry.contact_email = p.get('contact_email', '').strip()
        entry.phone         = p.get('phone', '').strip()
        entry.address       = p.get('address', '').strip()
        entry.notes         = p.get('notes', '').strip()
        entry.whatsapp      = p.get('whatsapp', '').strip()
        entry.abbreviation  = p.get('abbreviation', '').strip().upper() or None
        # Las preferencias de aviso solo existen para los clientes; para el resto
        # de categorías el formulario ni siquiera pinta los checkboxes, así que
        # leerlos ahí apagaría valores que nadie quiso cambiar.
        cambio_el_plazo = False
        if entry.category == 'CUSTOMER':
            entry.notify_email        = p.get('notify_email') == 'on'
            entry.notify_whatsapp     = p.get('notify_whatsapp') == 'on'
            entry.notify_on_create    = p.get('notify_on_create') == 'on'
            entry.notify_on_release   = p.get('notify_on_release') == 'on'
            entry.notify_on_documents = p.get('notify_on_documents') == 'on'
            entry.push_on_message     = p.get('push_on_message') == 'on'
            entry.push_on_create      = p.get('push_on_create') == 'on'
            entry.push_cliente_on_create = p.get('push_cliente_on_create') == 'on'
            entry.notify_sms          = p.get('notify_sms') == 'on'
            # El celular y su consentimiento. Un numero mal escrito no cierra
            # el modal: el error sale dentro del formulario y no se guarda
            # nada, para que no se pierda lo demas que se tecleo.
            problema = sms.aplicar(entry, p.get('sms_phone', ''),
                                   p.get('sms_consent') == 'on', request.user,
                                   ConsentimientoSms.FICHA, sms.ip_de(request))
            if problema:
                respuesta = HttpResponse(msg_error(problema), status=422)
                respuesta['HX-Retarget'] = '#ced-error'
                respuesta['HX-Reswap'] = 'innerHTML'
                return respuesta
            # El plazo de permanencia. Vacio significa "el de la empresa", asi
            # que se guarda NULL y no un cero: un cero avisaria de todo desde el
            # primer dia.
            dias = p.get('alert_days', '').strip()
            plazo_anterior = entry.alert_days
            entry.alert_days = int(dias) if dias.isdigit() and int(dias) > 0 else None
            # El plazo decide que entradas estan vencidas, y ese contador se
            # pinta una vez al cargar el tablero. Sin avisar a la pantalla, el
            # dato se guarda bien y el aviso sigue diciendo lo de antes, que es
            # exactamente lo que parece un cambio que no sirvio de nada.
            cambio_el_plazo = plazo_anterior != entry.alert_days
            # El idioma de sus correos y documentos. Uno que no se ofrece se
            # descarta: el valor viaja en el formulario. El formulario de
            # edicion ya no lo pinta, y sin el campo el idioma que tuviera se
            # queda como estaba en vez de volver al de la casa.
            if 'language' in p:
                idioma = p.get('language', '').strip()
                if idioma in dict(Catalog.LANGUAGE_CHOICES):
                    entry.language = idioma
        entry.save()
        respuesta = render(request, 'warehouse/partials/catalog_table.html',
                           _catalog_table_context(request, tenant,
                                                  catalog_scope_of(entry.category),
                                                  edit_success=f'{entry.name} updated.'))
        if cambio_el_plazo:
            respuesta['HX-Trigger'] = 'alertas-cambiadas'
        return respuesta
    return render(request, 'warehouse/partials/catalog_edit_form.html', {
        'entry': entry, 'sms_phone_bonito': sms.bonito(entry.sms_phone or '')})


@login_required
def catalog_delete(request, pk):
    tenant = get_tenant_or_404(request) ###### Usa tenant=tenant en get_object_or_404 072526 20:56
    profile = get_profile(request.user)
    if profile.is_customer():
        return HttpResponse(_('Permission denied.'), status=403)
    entry = get_object_or_404(Catalog, pk=pk, tenant=tenant) #####4.5. catalog_delete 072526 20:00
    if not profile.can_edit_catalog(entry.category):
        return HttpResponse(_('Permission denied.'), status=403)
    if request.method == 'POST':
        entry.active = False
        entry.save()
        return render(request, 'warehouse/partials/catalog_table.html',
                      _catalog_table_context(request, tenant,
                                             catalog_scope_of(entry.category)))
    return HttpResponse(status=405)


@login_required
def catalog_list(request):
    tenant = get_tenant_or_404(request) ##### 072526 13:20 3.6. catalog_list, catalog_autocomplete
    scope = _catalog_scope(request)
    return render(request, 'warehouse/partials/catalog_table.html',
                  _catalog_table_context(request, tenant, scope))
    ##})


def _correo_de_la_ficha(cliente):
    """
    El correo de la ficha del cliente, para proponerlo en el alta de su usuario.

    La ficha admite varias direcciones separadas por comas -- los avisos de
    operaciones van a todas -- pero un correo de recuperacion es de una
    persona, asi que se propone solo la primera. Y solo si esta libre: el
    correo de recuperacion no se repite entre cuentas, de modo que proponer
    el mismo al segundo usuario del cliente seria proponerle un error.
    """
    primero = (cliente.contact_email or '').split(',')[0].strip()
    if not primero or User.objects.filter(email__iexact=primero).exists():
        return ''
    return primero


@login_required
def customer_access(request, pk):
    """
    Quien entra al sistema por parte de un cliente, y como darle acceso a otro.

    Vive en la ficha del cliente y no en la pestana Users a proposito. Dar de
    alta a un cliente y darle acceso eran dos caminos separados, y de ahi salian
    las dos formas de quedarse a medias: un usuario 'customer' sin cliente
    -- que no ve nada -- y un cliente sin nadie que pueda entrar. La primera ya
    es imposible; la segunda ahora se ve en la propia lista, marcada "sin
    acceso", y se arregla desde el mismo sitio donde se nota.

    El permiso es el de usuarios y no el del catalogo: dar acceso es repartir
    una llave, no editar una ficha.
    """
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)
    if not profile.can_manage_users():
        return HttpResponse(_('Permission denied.'), status=403)

    cliente = get_object_or_404(Catalog, pk=pk, tenant=tenant, category='CUSTOMER')

    msg, msg_is_error = '', False
    if request.method == 'POST':
        uname = request.POST.get('username', '').strip()
        pwd   = request.POST.get('password', '').strip()
        # El correo de recuperacion, desde el alta. Es opcional -- se puede dar
        # acceso a quien no tiene correo, o no lo tiene a mano -- pero pedirlo
        # aqui es lo unico que evita el circulo de antes: sin correo no hay
        # "olvide mi contrasena", y para ponerselo habia que entrar primero.
        correo = request.POST.get('email', '').strip()
        problema_correo = revisar_el_correo(correo)
        if not (uname and pwd):
            msg, msg_is_error = _('Username and password are both required.'), True
        elif User.objects.filter(username=uname).exists():
            # El nombre de usuario es unico en toda la plataforma, no por
            # empresa: sin esta comprobacion el alta reventaria a mitad.
            msg = _('Username "%(usuario)s" is already taken. Nothing was '
                    'created — pick a different username.') % {'usuario': uname}
            msg_is_error = True
        elif problema_correo:
            msg, msg_is_error = problema_correo, True
        else:
            with transaction.atomic():
                u = User.objects.create_user(username=uname, password=pwd,
                                             email=correo)
                UserProfile.objects.create(
                    user=u, tenant=tenant, role='customer', customer=cliente)
            msg = _('"%(usuario)s" can now sign in as %(cliente)s. The password '
                    'is not stored anywhere — hand it over now.') % {
                        'usuario': uname, 'cliente': cliente.name}
            if not correo:
                msg += ' ' + _('Without a recovery email, only you can reset '
                               'their password.')

    usuarios = (User.objects
                .filter(profile__tenant=tenant, profile__customer=cliente,
                        profile__role='customer')
                .order_by('username'))

    return render(request, 'warehouse/partials/customer_access.html', {
        'cliente': cliente, 'usuarios': usuarios,
        'msg': msg, 'msg_is_error': msg_is_error,
        'correo_sugerido': _correo_de_la_ficha(cliente),
    })


@login_required
def catalog_autocomplete(request):
    tenant = get_tenant_or_404(request)  ##### 072526 13:17 3.6. catalog_list, catalog_autocomplete
    category = request.GET.get('category','')
    q        = request.GET.get('q','')
    entries  = Catalog.objects.filter(tenant=tenant, category=category, active=True) ##### 072526 tenant=tenant,
    if q: entries = entries.filter(name__icontains=q)
    return JsonResponse([{'id': e.pk, 'name': e.name} for e in entries[:20]], safe=False)


# ── USER MANAGEMENT ───────────────────────────────────────────────────────────

def _perfil_de(user):
    """
    El perfil de otro usuario, sin inventarlo si no lo tiene.

    `get_profile` crea uno sobre la marcha, que es lo que hace falta para quien
    esta navegando pero no para el usuario sobre el que se actua: fabricarle un
    perfil solo para poder compararlo seria darle un rol que nadie le dio.
    """
    return UserProfile.objects.filter(user=user).first()


def _usuarios_agrupados(tenant):
    """
    Los usuarios de la empresa, con los de cada cliente juntos.

    Por nombre de usuario quedaban repartidos por toda la lista, asi que para
    ver quien tiene acceso por parte de un cliente habia que leerla entera y ir
    apuntando. Ahora van primero los de la casa -- los que no cuelgan de ningun
    cliente -- y despues cada cliente con su gente seguida.

    `nulls_first` es lo que pone arriba a los de la casa: no tener cliente es
    justamente lo que los define.
    """
    return (User.objects
            .filter(profile__tenant=tenant)
            .select_related('profile', 'profile__customer')
            .order_by(F('profile__customer__name').asc(nulls_first=True), 'username'))


def _incoherencia_rol_cliente(role, cid):
    """
    Por que un usuario no puede llevar a la vez un cliente y un rol de la casa.

    El formulario ofrece el rol y el cliente como dos campos sueltos, asi que
    se podia dar de alta a alguien "para un cliente" y dejarle el rol `staff`
    que viene por omision. El perfil quedaba con cliente y con rol de operador,
    y `customer_ops_filter` solo acota a quien tiene rol 'customer': ese
    usuario veia **todas las operaciones de la empresa**, incluidas las de los
    demas clientes, mientras quien lo creo pensaba que le habia dado un acceso
    limitado. No era un fallo del filtro sino de la pantalla que permitia
    describir mal a una persona.

    Al reves tambien importa, aunque no abra nada: un 'customer' sin cliente no
    alcanza ninguna operacion -- es el fail-closed de `customer_ops_filter` --,
    asi que se le entrega a alguien una cuenta que no le sirve para nada y el
    "no veo mis operaciones" tarda dias en llegar.

    Devuelve el texto del rechazo, o cadena vacia si la combinacion es buena.
    """
    if cid and role != 'customer':
        return _('A user linked to a customer must have the role "customer". '
                 '"%(rol)s" is a company role and would see every operation of '
                 'every customer. Nothing was changed.') % {'rol': role}
    # El desplegable del alta de personal ya no ofrece 'customer', pero eso es
    # solo el HTML: el rechazo tiene que estar aqui, que es donde se decide.
    if role == 'customer' and not cid:
        return _('A customer user needs the customer it belongs to; without '
                 'it the account cannot see a single operation. Nothing was '
                 'changed.')
    return ''


@login_required
def user_management(request):
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)
    if not profile.can_manage_users():
        return HttpResponse(_('Permission denied.'), status=403)
    users    = _usuarios_agrupados(tenant)
    profiles = {p.user_id: p for p in UserProfile.objects.select_related('customer').filter(tenant=tenant)}
    customers = Catalog.objects.filter(category='CUSTOMER', active=True, tenant=tenant).order_by('name')
    msg = ''
    # El template pintaba cualquier msg como exito, con su palomita, incluso los
    # rechazos. Con esto los errores se ven como errores.
    msg_is_error = False
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'create':
            uname = request.POST.get('username','').strip()
            pwd   = request.POST.get('password','').strip()
            role  = request.POST.get('role','staff')
            cid   = request.POST.get('customer_id','').strip()
            # El formulario pinta el campo desde siempre y el alta lo tiraba.
            # Ahora importa de verdad: sin contrasena de borrado configurada,
            # el usuario no puede borrar nada.
            del_pwd = request.POST.get('delete_password','').strip()
            # El correo de recuperacion, opcional, desde el alta. Ver
            # `customer_access`: sin el, quien olvide su contrasena depende de
            # que alguien de esta misma pantalla se la reasigne.
            correo = request.POST.get('email','').strip()
            problema_correo = revisar_el_correo(correo)
            if uname and pwd and not profile.can_assign_role(role):
                # El rol llegaba del formulario y se guardaba tal cual, asi que
                # un administrador podia nombrar un 'superadmin' y quedar por
                # debajo de alguien a quien acababa de crear.
                msg = _('You cannot create a user with the role "%(rol)s".') % {'rol': role}
                msg_is_error = True
            elif uname and pwd and _incoherencia_rol_cliente(role, cid):
                msg = _incoherencia_rol_cliente(role, cid)
                msg_is_error = True
            elif uname and pwd and problema_correo:
                msg, msg_is_error = problema_correo, True
            elif uname and pwd:
                if not User.objects.filter(username=uname).exists():
                    u = User.objects.create_user(username=uname, password=pwd,
                                                 email=correo)
                    cat = Catalog.objects.filter(pk=int(cid), tenant=tenant).first() if cid else None
                    nuevo_perfil = UserProfile.objects.create(
                        user=u, role=role, customer=cat, tenant=tenant)
                    if del_pwd:
                        nuevo_perfil.set_delete_password(del_pwd)
                        nuevo_perfil.save(update_fields=['delete_password'])
                    # La contrasena ya no queda guardada en claro, asi que esta
                    # pantalla no va a poder recordarla: se dice aqui, una vez.
                    # El nombre del rol, no su codigo. El mensaje decia
                    # 'staff' mientras el desplegable de al lado ofrecia
                    # "Operador": quien acababa de elegir uno leia el otro.
                    msg = _('User "%(usuario)s" created with role "%(rol)s". '
                            'The password is not stored anywhere — write it '
                            'down or set a new one later.') % {
                                'usuario': uname,
                                'rol': dict(ROLE_CHOICES).get(role, role)}
                    if not correo:
                        msg += ' ' + _('Without a recovery email, they cannot '
                                       'reset it themselves.')
                else:
                    msg = _('Username "%(usuario)s" already exists.') % {'usuario': uname}
                    msg_is_error = True
        # Aqui vivian 'create_customer' -- el cliente y su primer usuario a la
        # vez -- y 'create_customer_user'. Las dos se mudaron a la ficha del
        # cliente (`customer_access`): el cliente y su acceso son la misma
        # decision, y tenerlos en dos pantallas era lo que producia las dos
        # formas de quedarse a medias -- un usuario sin cliente, que no ve nada,
        # y un cliente sin nadie que pueda entrar. La segunda ahora se ve en la
        # propia lista de clientes, marcada, y se arregla desde alli.
        elif action == 'delete':
            uid = request.POST.get('user_id')
            u   = get_object_or_404(User, pk=uid, profile__tenant=tenant)
            if not profile.can_manage_user(_perfil_de(u)):
                msg = _('You cannot manage the account of "%(usuario)s".') % {'usuario': u.username}
                msg_is_error = True
            elif u != request.user:
                u.delete()
                msg = _('User deleted.')
        elif action == 'change_password':
            uid = request.POST.get('user_id')
            new_pwd = request.POST.get('new_password','').strip()
            if uid and new_pwd:
                u = get_object_or_404(User, pk=uid, profile__tenant=tenant)
                # Validar solo el rol dejaba la puerta entornada: sin esto un
                # administrador no podia nombrar un superadmin, pero si cambiarle
                # la contrasena al que ya hubiera y entrar como el.
                if not profile.can_manage_user(_perfil_de(u)):
                    msg = _('You cannot change the password of "%(usuario)s".') % {'usuario': u.username}
                    msg_is_error = True
                else:
                    # Solo la de Django, cifrada. Antes se guardaba ademas una
                    # copia en claro en el perfil para poder repintarla en la
                    # tabla; el precio era tener todas las contrasenas de la
                    # empresa legibles en la base.
                    u.set_password(new_pwd)
                    u.save()
                    msg = _('Password updated for "%(usuario)s". It is not '
                            'stored anywhere — hand it over now.') % {
                                'usuario': u.username}
        elif action == 'set_delete_password':
            # Tiene accion propia, y no el formulario de edicion, porque la fila
            # ofrecia dos campos de contrasena muy distintos: el ancho de la
            # izquierda cambia la contrasena de acceso y el estrecho del final
            # la de borrado. Quien queria lo segundo tenia buenas razones para
            # escribir en lo primero, y el efecto era cambiarle a alguien la
            # contrasena con la que entra.
            uid = request.POST.get('user_id')
            nueva = request.POST.get('delete_password', '').strip()
            u = get_object_or_404(User, pk=uid, profile__tenant=tenant)
            objetivo = _perfil_de(u)
            if not profile.can_manage_user(objetivo):
                msg = _('You cannot change the delete password of "%(usuario)s".') % {'usuario': u.username}
                msg_is_error = True
            elif objetivo is None:
                msg = _('"%(usuario)s" has no profile in this company.') % {'usuario': u.username}
                msg_is_error = True
            else:
                objetivo.set_delete_password(nueva)
                objetivo.save(update_fields=['delete_password'])
                msg = (_('Delete password set for "%(usuario)s".') % {'usuario': u.username}
                       if nueva else
                       _('Delete password removed for "%(usuario)s" — they can '
                         'no longer delete anything.') % {'usuario': u.username})
        elif action == 'update_role':
            uid  = request.POST.get('user_id')
            role = request.POST.get('role','staff')
            cid  = request.POST.get('customer_id','').strip()
            del_pwd = request.POST.get('delete_password','').strip()
            u    = get_object_or_404(User, pk=uid, profile__tenant=tenant)
            if not profile.can_manage_user(_perfil_de(u)) or not profile.can_assign_role(role):
                msg = _('You cannot assign the role "%(rol)s" to "%(usuario)s".') % {
                    'rol': role, 'usuario': u.username}
                msg_is_error = True
            elif _incoherencia_rol_cliente(role, cid):
                msg = _incoherencia_rol_cliente(role, cid)
                msg_is_error = True
            else:
                p, _creado = UserProfile.objects.get_or_create(
                    user=u, defaults={'tenant': tenant})
                p.role     = role
                p.customer = Catalog.objects.filter(pk=int(cid), tenant=tenant).first() if cid else None
                if del_pwd:
                    # Cifrada: es el control que autoriza a borrar, y estuvo
                    # guardada en claro y a la vista en esta misma pantalla.
                    p.set_delete_password(del_pwd)
                p.save()
                msg = _('User "%(usuario)s" updated.') % {'usuario': u.username}
        users    = _usuarios_agrupados(tenant)
        profiles = {p.user_id: p for p in UserProfile.objects.select_related('customer').filter(tenant=tenant)}

    users    = _usuarios_agrupados(tenant)
    profiles = {p.user_id: p for p in UserProfile.objects.select_related('customer').filter(tenant=tenant)}
    # Se recalcula despues del POST para que incluya un cliente recien creado.
    customers = Catalog.objects.filter(category='CUSTOMER', active=True, tenant=tenant).order_by('name')
    return render(request, 'warehouse/partials/user_management.html', {
        'users': users, 'profiles': profiles,
        'customers': customers, 'msg': msg, 'msg_is_error': msg_is_error,
        'request': request,
        # Para no ofrecer en el desplegable un rol que la vista va a rechazar.
        'profile': profile,
    })


# ── DEBUG ─────────────────────────────────────────────────────────────────────

@login_required
def debug_catalog(request):
    tenant = get_tenant_or_404(request)
    def to_list(qs):
        return [{'id': e.pk, 'name': e.name} for e in qs]
    return JsonResponse({
        'customers':    to_list(Catalog.objects.filter(category='CUSTOMER',    active=True, tenant=tenant).order_by('name')),
        'shippers':     to_list(Catalog.objects.filter(category='SHIPPER',     active=True, tenant=tenant).order_by('name')),
        'carriers':     to_list(Catalog.objects.filter(category='CARRIER',     active=True, tenant=tenant).order_by('name')),
        'bundle_types': to_list(Catalog.objects.filter(category='BUNDLE_TYPE', active=True, tenant=tenant).order_by('name')),
    })


# ── MOBILE ────────────────────────────────────────────────────────────────────

@login_required
def mobile_dashboard(request):
    # La vuelta al movil desde el enlace de la cuenta del tablero.
    if request.GET.get('vista') == 'movil':
        request.session['vista'] = 'movil'
    tenant = get_tenant_or_404(request)
    profile = get_profile(request.user)
    ops = WarehouseOperation.objects.filter(tenant=tenant).select_related(
        'customer','shipper','carrier','bundle_type')
    # `?q=` aqui es la busqueda del panel Digital (el QR), no la de la tabla.
    ops, en_historico = acotar_operaciones(request, customer_ops_filter(request.user, ops),
                                           con_busqueda=False)
    ops = ops[:200]
    def cat_json(category):
        return json.dumps([
            {'id': e.pk, 'name': e.name}
            for e in Catalog.objects.filter(category=category, active=True, tenant=tenant).order_by('name')
        ])
    context = {
        'profile': profile,
        'is_home': profile.is_home(),
        'tenant': tenant,
        'operations': ops,
        'en_historico': en_historico,
        'operational_entries': _catalog_entries(tenant, 'operational'),
        'customer_entries':    _catalog_entries(tenant, 'customers'),
        'can_edit_operational': profile.can_edit_catalog('SHIPPER'),
        'can_edit_customers':   profile.can_edit_catalog('CUSTOMER'),
        # Repartir el acceso de un cliente va por el permiso de usuarios y no
        # por el del catalogo: editar una ficha y dar una llave no son lo
        # mismo. `_catalog_table_context` lo pone tambien, para cuando la tabla
        # se repinta sola; aqui hace falta para la primera carga.
        'puede_dar_acceso':     profile.can_manage_users(),
        'customers_json':    cat_json('CUSTOMER'),
        'shippers_json':     cat_json('SHIPPER'),
        'carriers_json':     cat_json('CARRIER'),
        'bundle_types_json': cat_json('BUNDLE_TYPE'),
        # Los tipos de operacion salen del modelo, igual que en el tablero.
        # Escritos a mano aqui, el movil se quedo con dos de los cuatro: el
        # trasbordo y la revision no se podian capturar desde la pantalla en la
        # que mas se captura.
        'tipos_de_operacion': WarehouseOperation.TYPE_CHOICES,
        # Las bodegas y las posiciones que se pueden elegir al capturar. Es el
        # mismo contexto que el tablero: la captura de verdad se hace andando
        # por la bodega con el telefono, asi que preguntar donde se guarda la
        # mercancia solo en el escritorio era preguntarlo donde no se sabe.
        'warehouses': Warehouse.objects.filter(tenant=tenant, active=True),
        'locations':  Location.objects.filter(
            tenant=tenant, active=True).select_related('warehouse'),
    }
    return render(request, 'warehouse/mobile.html', context)


@login_required
@require_GET
def exit_entry_totals(request):
    tenant = get_tenant_or_404(request) #####072526 13:28 3.7. exit_entry_totals
    ids_str = request.GET.get('ids', '')
    if not ids_str:
        return JsonResponse({})
    custom_ids = [x.strip() for x in ids_str.split(',') if x.strip()]
    entries = WarehouseOperation.objects.filter(
        tenant=tenant, #####072526 13:28 3.7. exit_entry_totals
        custom_id__in=custom_ids, operation_type='ENTRY'
    ).select_related('shipper', 'bundle_type')

    total_qty  = 0
    total_lbs  = 0
    total_kgs  = 0
    desc_parts = []
    po_parts   = []
    shippers   = set()
    bundle_types = set()

    for e in entries:
        total_qty += e.bundle_qty or 0
        total_lbs += float(e.weight_lbs or 0)
        total_kgs += float(e.weight_kgs or 0)
        if e.description:
            desc_parts.append(e.description)
        if e.po_order:
            po_parts.append(e.po_order)
        s = e.get_shipper_display()
        if s and s != '—': shippers.add(s)
        bt = e.get_bundle_type_display_name()
        if bt and bt != '—': bundle_types.add(bt)

    shipper_val     = list(shippers)[0] if len(shippers) == 1 else ('VARIOUS' if shippers else '')
    bundle_type_val = ', '.join(bundle_types) if bundle_types else ''

    return JsonResponse({
        'bundle_qty':   total_qty,
        'weight_lbs':   round(total_lbs, 2),
        'weight_kgs':   round(total_kgs, 2),
        'description':  ' / '.join(desc_parts),
        'po_order':     ' / '.join(po_parts),
        'shipper':      shipper_val,
        'bundle_type':  bundle_type_val,
    })


@login_required
def operation_edit(request, pk):
    tenant = get_tenant_or_404(request) #### Usa tenant=tenant en get_object_or_404 072526 21:05
    op = get_object_or_404(WarehouseOperation, pk=pk, tenant=tenant) ##### 5.5. operation_edit 072526 20:15
    profile = get_profile(request.user)
    # El staff tambien corrige: exigir `is_home()` dejaba al operador que
    # captura sin forma de arreglar un peso mal tecleado, y ademas el boton
    # Edit le aparecia en la tabla y respondia 403.
    if not profile.can_edit_operations() and not profile.is_customer():
        return HttpResponse(_('Permission denied.'), status=403)
    if not customer_can_access_op(request.user, op):
        return HttpResponse(_('Permission denied.'), status=403)

    if request.method == 'POST':
        p = request.POST
        def to_dec(v):
            try:
                from decimal import Decimal
                return Decimal(v) if v and str(v).strip() else None
            except: return None
        def to_int(v):
            try: return int(v) if v and str(v).strip() else None
            except: return None

        # La misma comprobacion que al capturar. Sin ella, corregir seria la
        # puerta de atras por la que entra el cero de mas: la pantalla avisa
        # mientras se teclea, pero un aviso que no frena el guardado no es un
        # candado. El mensaje sale arriba del formulario y no se pierde nada
        # de lo tecleado, porque el formulario no se vuelve a pintar.
        errores_de_pedimento = pedimentos.errores_de_casillas(
            p.get('ped_aduana'), p.get('ped_patente'), p.get('ped_consecutivo'))
        if errores_de_pedimento and not profile.is_customer():
            return HttpResponse(format_html(
                '<div class="msg-error">&#10007; {}</div>',
                ' '.join(str(e) for e in errores_de_pedimento)), status=422)

        if profile.is_customer():
            op.customer_notes = p.get('customer_notes', op.customer_notes or '')
            op.save(update_fields=['customer_notes', 'updated_at'])
        else:
            op.date             = p.get('date', str(op.date))
            op.entry_dispatched = p.get('entry_dispatched', '')
            op.invoice          = p.get('invoice', '')
            op.po_order         = p.get('po_order', '')
            op.seal             = p.get('seal', '')
            op.pro              = p.get('pro', '')
            op.trailer          = p.get('trailer', '')
            op.bundle_qty       = to_int(p.get('bundle_qty'))
            op.weight_lbs       = to_dec(p.get('weight_lbs'))
            op.weight_kgs       = to_dec(p.get('weight_kgs'))
            op.description      = p.get('description', '')
            op.note             = p.get('note', '')
            op.damage           = p.get('damage') == '1'
            op.damage_description = p.get('damage_description', '')
            op.customer_notes   = p.get('customer_notes', op.customer_notes or '')
            op.customer_name_manual  = p.get('customer_name_manual', op.customer_name_manual or '')
            op.shipper_name_manual   = p.get('shipper_name_manual',  op.shipper_name_manual  or '')
            op.carrier_name_manual   = p.get('carrier_name_manual',  op.carrier_name_manual  or '')
            op.bundle_type_manual    = p.get('bundle_type_manual',   op.bundle_type_manual   or '')
            # Nuevos campos
            op.ref_aa = p.get('ref_aa', op.ref_aa or '')
            op.ref_dys = p.get('ref_dys', op.ref_dys or '')
            op.pedimento = p.get('pedimento', op.pedimento or '')
            # Las tres casillas del pedimento tambien se corrigen. Solo se
            # tocan si el formulario las mando: hay pantallas de edicion que
            # no las llevan, y ausencia no es borrado.
            if 'ped_aduana' in p or 'ped_patente' in p or 'ped_consecutivo' in p:
                op.ped_aduana      = pedimentos.solo_digitos(p.get('ped_aduana'))
                op.ped_patente     = pedimentos.solo_digitos(p.get('ped_patente'))
                op.ped_consecutivo = pedimentos.solo_digitos(p.get('ped_consecutivo'))
            if 'eta' in p:
                op.eta = parse_date_or_none(p.get('eta'))
            if 'has_serial_numbers_present' in p:
                op.has_serial_numbers = bool(p.get('has_serial_numbers'))
            if 'lleva_inspeccion_present' in p:
                op.lleva_inspeccion = bool(p.get('lleva_inspeccion'))
            # Donde queda la mercancia tambien se corrige: hasta ahora solo se
            # podia poner al capturar, asi que una posicion mal elegida se
            # quedaba puesta para siempre. El tipo no se toca al editar, de modo
            # que el que manda es el que la operacion ya tiene: en una salida o
            # una revision esto deja los dos campos en None, que es lo que valen.
            op.warehouse, op.location = ubicacion_del_post(p, tenant, op.operation_type)
            op.save()
            guardar_pedidos_de_entrada(op, p)

            # El valor de mercancia no vive en la operacion sino en su renglon
            # de la hoja de impuestos, asi que se guarda alli. Se admite una
            # suma -- `500+700`, para el embarque con dos facturas -- y se
            # guarda la cuenta y no solo el total.
            #
            # Solo se toca si el formulario lo mando: hay pantallas de edicion
            # que no lo llevan, y ausencia no es borrado. Una cadena vacia si
            # es borrado, que es como se quita un valor puesto por error.
            if 'valor_mercancia' in p or 'factura_present' in p:
                renglon = RenglonDeImpuestos.objects.filter(operation=op).first()
                if renglon is None:
                    renglon = enlazar_renglon_de_impuestos(op, request.user)
                if renglon is not None and 'factura_present' in p:
                    # El check de «ya tenemos la factura». No sustituye al
                    # archivo: si el expediente ya lo tiene, el archivo manda y
                    # esto no cambia nada.
                    renglon.factura_manual = bool(p.get('tiene_factura'))
                    renglon.save(update_fields=['factura_manual', 'updated_at'])
                if renglon is not None and 'valor_mercancia' in p:
                    expresion = (p.get('valor_mercancia') or '').strip()
                    try:
                        valor = (impuestos.resolver_expresion(expresion)
                                 if expresion else None)
                    except impuestos.ExpresionInvalida:
                        return HttpResponse(format_html(
                            '<div class="msg-error">&#10007; {}</div>',
                            _('"%(x)s" is not a sum. Type a number, or an '
                              'addition like 500+700.') % {'x': expresion[:40]}),
                            status=422)
                    # Si el valor cambia se guarda el anterior: en tres meses
                    # eso dice cuanto se despegan las proformas de la factura.
                    if (valor is not None and renglon.valor_mercancia is not None
                            and valor != renglon.valor_mercancia):
                        renglon.valor_anterior = renglon.valor_mercancia
                    anterior = renglon.propuesta()
                    renglon.valor_expresion = expresion
                    renglon.valor_mercancia = valor
                    # La cifra de la hoja del cliente sigue al valor nuevo,
                    # salvo que la casa la haya tecleado a mano.
                    renglon.seguir_la_propuesta(anterior)
                    renglon.updated_by = request.user
                    renglon.save()

        if request.headers.get('HX-Request'):
            return HttpResponse(
                '<script>'
                'document.getElementById("modal")?.classList.remove("on");'
                'if(typeof htmx !== "undefined") htmx.ajax("GET", "/operations/search/", {target:"#ops-table", swap:"innerHTML"});'
                '</script>'
            )
        else:
            return HttpResponse(
                '<script>'
                'if(window.opener){'
                '   if(typeof window.opener.htmx !== "undefined"){'
                '       window.opener.htmx.ajax("GET", "/operations/search/", {target:"#ops-table", swap:"innerHTML"});'
                '   } else {'
                '       window.opener.location.reload();'
                '   }'
                '   window.close();'
                '} else {'
                '   window.location.href = "/dashboard/";'
                '}'
                '</script>'
            )

    # El valor de mercancia sale del renglon de la hoja de impuestos, que es
    # donde vive. Solo se ofrece cuando hay renglon que tocar -- entradas con
    # cliente --: en una salida no habria donde guardarlo.
    renglon_de_impuestos = RenglonDeImpuestos.objects.filter(operation=op).first()

    edit_fields = [
        ('Date',             'date',             str(op.date)),
        ('Type',             'operation_type',   op.operation_type),
        ('Entries Disp.',    'entry_dispatched',  op.entry_dispatched),
        ('Customer',         'customer_name_manual', op.get_customer_display()),
        ('Shipper',          'shipper_name_manual',  op.get_shipper_display()),
        ('Invoice',          'invoice',          op.invoice),
        ('PO / Order',       'po_order',         op.po_order),
        ('Seal',             'seal',             op.seal),
        ('Carrier',          'carrier_name_manual',  op.get_carrier_display()),
        ('PRO',              'pro',              op.pro),
        ('Trailer',          'trailer',          op.trailer),
        ('Bundle Type',      'bundle_type_manual',   op.get_bundle_type_display_name()),
        ('Bundle Qty',       'bundle_qty',       op.bundle_qty),
        ('Weight LBS',       'weight_lbs',       op.weight_lbs),
        ('Weight KGS',       'weight_kgs',       op.weight_kgs),
        ('Description',      'description',      op.description),
        ('Note',             'note',             op.note),
        ('Damage Desc.',     'damage_description', op.damage_description),
        ('REF AA',           'ref_aa',           op.ref_aa or ''),
        ('DYS',              'ref_dys',          op.ref_dys or ''),
        # El pedimento no es un campo de texto: son tres casillas con su largo
        # fijo, mas el ETA y la casilla de numeros de serie. La plantilla las
        # reconoce por este nombre y mete el bloque compartido, el mismo que
        # usan la captura del tablero y la del telefono. Corregir un pedimento
        # tiene que pasar por la misma comprobacion que capturarlo; si no, el
        # cero de mas entra por la puerta de atras.
        ('PEDIMENTO',        '__pedimento__',    ''),
    ]
    if op.operation_type == 'ENTRY' and op.customer_id:
        edit_fields.insert(
            7, (_('Goods value USD'), 'valor_mercancia',
                renglon_de_impuestos.valor_expresion if renglon_de_impuestos else ''))
        # El check va como marcador, igual que el pedimento: la plantilla lo
        # reconoce por el nombre y pinta una casilla en vez de un campo.
        edit_fields.insert(
            8, (_('Invoice received'), '__factura__',
                bool(renglon_de_impuestos.tiene_factura)
                if renglon_de_impuestos else False))
    contexto = {
        'operation': op, 'edit_fields': edit_fields,
        'tipos_de_operacion': WarehouseOperation.TYPE_CHOICES,
        'profile': profile,
    }
    contexto.update(contexto_de_ubicacion(tenant, op.operation_type))
    return render(request, 'warehouse/partials/operation_edit.html', contexto)


@login_required
def report_generator_excel(request):
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment
    except ImportError:
        return HttpResponse('openpyxl not installed. Run: pip install openpyxl', status=500)

    tenant = get_tenant_or_404(request)
    ops_ids = request.GET.get('ids','').split(',')
    ops = WarehouseOperation.objects.filter(pk__in=[i for i in ops_ids if i], tenant=tenant).select_related(
        'customer','shipper','carrier','bundle_type').order_by('-date', '-created_at', '-id')
    ops = customer_ops_filter(request.user, ops)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Operations Report'

    header_font = Font(bold=True, color='FFFFFF')
    header_fill = PatternFill('solid', fgColor='0F172A')
    headers = ['#','Date','Custom ID','Type','Status','Customer','Shipper','Carrier',
               'Invoice','PO/Order','Seal','PRO','Trailer','Bundle Type',
               'Bundle Qty','Weight LBS','Weight KGS','Description','Note',
               'Entries Dispatched','Damage','Email Sent', 'REF AA', 'DYS', 'PEDIMENTO']

    for col, h in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=h)
        cell.font   = header_font
        cell.fill   = header_fill
        cell.alignment = Alignment(horizontal='center')

    for row, op in enumerate(ops, 2):
        ws.append([
            op.pk, str(op.date), op.custom_id, op.get_operation_type_display(),
            op.status,
            op.get_customer_display(), op.get_shipper_display(), op.get_carrier_display(),
            op.invoice or '', op.po_order or '', op.seal or '',
            op.pro or '', op.trailer or '', op.get_bundle_type_display_name(),
            op.bundle_qty, float(op.weight_lbs) if op.weight_lbs else None,
            float(op.weight_kgs) if op.weight_kgs else None,
            op.description or '', op.note or '', op.entry_dispatched or '',
            'Yes' if op.damage else 'No', 'Yes' if op.email_sent else 'No',
            op.ref_aa or '', op.ref_dys or '', op.pedimento or '',
        ])

    for col in ws.columns:
        max_len = max((len(str(cell.value)) if cell.value else 0) for cell in col)
        ws.column_dimensions[col[0].column_letter].width = min(max_len + 3, 40)

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    resp = HttpResponse(buf.read(),
                        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    resp['Content-Disposition'] = 'attachment; filename="operations_report.xlsx"'
    return resp


# ── IMPORT / EXPORT — OPERATIONS ─────────────────────────────────────────────

@login_required
def operations_layout(request):
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment
    except ImportError:
        return HttpResponse('openpyxl not installed.', status=500)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Operations Import'

    headers = [
        'date (YYYY-MM-DD)', 'operation_type (ENTRY/EXIT/TD/RD)', 'customer_name',
        'shipper_name', 'carrier_name', 'bundle_type_name',
        'invoice', 'po_order', 'seal', 'pro', 'trailer',
        'bundle_qty', 'weight_lbs', 'weight_kgs',
        'description', 'note', 'damage (yes/no)', 'damage_description',
        'entry_dispatched', 'ref_aa', 'ref_dys', 'pedimento',
    ]
    hfont = Font(bold=True, color='FFFFFF')
    hfill = PatternFill('solid', fgColor='0F172A')
    for col, h in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=h)
        cell.font = hfont
        cell.fill = hfill
        cell.alignment = Alignment(horizontal='center')
        ws.column_dimensions[cell.column_letter].width = max(len(h) + 4, 16)

    ws.append([
        '2026-04-01', 'ENTRY', 'ACME Corp', 'Fast Ship', 'SuperCarrier', 'PALLET',
        'INV-001', 'PO-001', 'SEAL-001', 'PRO-001', 'TRAIL-001',
        10, 500.00, 226.80,
        'Electronic components', 'Handle with care', 'no', '',
        '', '', '', '',
    ])
    ws['A2'].font = Font(italic=True, color='94a3b8')

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    resp = HttpResponse(buf.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    resp['Content-Disposition'] = 'attachment; filename="operations_import_layout.xlsx"'
    return resp


@login_required
@require_POST
def operations_import(request):
    tenant = get_tenant_or_404(request)
    profile = get_profile(request.user)
    if not profile.can_create_operations():
        return HttpResponse(_('Permission denied.'), status=403)
    try:
        import openpyxl
    except ImportError:
        return HttpResponse('openpyxl not installed.', status=500)

    f = request.FILES.get('import_file')
    if not f:
        return HttpResponse(_('No file uploaded.'), status=400)

    try:
        wb = openpyxl.load_workbook(f, data_only=True)
        ws = wb.active
        created = 0
        errors = []

        for row_idx, row in enumerate(ws.iter_rows(min_row=3, values_only=True), start=3):
            if not any(row):
                continue
            try:
                date_val, op_type, cust_name, shipper_name, carrier_name, bundle_name, \
                invoice, po_order, seal, pro, trailer, \
                bundle_qty, weight_lbs, weight_kgs, \
                description, note, damage_str, damage_desc, entry_disp, \
                ref_aa, ref_dys, pedimento = (list(row) + [None]*25)[:22]

                if not date_val or not op_type:
                    continue

                from datetime import date as date_cls
                if hasattr(date_val, 'date'):
                    op_date = date_val.date()
                elif isinstance(date_val, date_cls):
                    op_date = date_val
                else:
                    from datetime import datetime
                    op_date = datetime.strptime(str(date_val), '%Y-%m-%d').date()

                op_type = str(op_type).strip().upper()
                if op_type not in dict(WarehouseOperation.TYPE_CHOICES):
                    errors.append(f'Row {row_idx}: invalid type "{op_type}"')
                    continue

                def find_cat(name, category):
                    if not name: return None, ''
                    name = str(name).strip()
                    obj = Catalog.objects.filter(category=category, name__iexact=name, active=True, tenant=tenant).first()
                    return (obj, '') if obj else (None, name)

                cust_obj, cust_manual       = find_cat(cust_name, 'CUSTOMER')
                ship_obj, ship_manual       = find_cat(shipper_name, 'SHIPPER')
                carr_obj, carr_manual       = find_cat(carrier_name, 'CARRIER')
                bundle_obj, bundle_manual   = find_cat(bundle_name, 'BUNDLE_TYPE')

                from decimal import Decimal
                def to_dec(v):
                    try: return Decimal(str(v)) if v is not None and str(v).strip() else None
                    except: return None
                def to_int(v):
                    try: return int(v) if v is not None else None
                    except: return None

                op = WarehouseOperation(
                    tenant=tenant,
                    date=op_date, operation_type=op_type,
                    customer=cust_obj, customer_name_manual=cust_manual,
                    shipper=ship_obj, shipper_name_manual=ship_manual,
                    carrier=carr_obj, carrier_name_manual=carr_manual,
                    bundle_type=bundle_obj, bundle_type_manual=bundle_manual,
                    invoice=str(invoice or '').strip(),
                    po_order=str(po_order or '').strip(),
                    seal=str(seal or '').strip(),
                    pro=str(pro or '').strip(),
                    trailer=str(trailer or '').strip(),
                    bundle_qty=to_int(bundle_qty),
                    weight_lbs=to_dec(weight_lbs),
                    weight_kgs=to_dec(weight_kgs),
                    description=str(description or '').strip(),
                    note=str(note or '').strip(),
                    damage=str(damage_str or '').strip().lower() == 'yes',
                    damage_description=str(damage_desc or '').strip(),
                    entry_dispatched=str(entry_disp or '').strip(),
                    created_by=request.user,
                    ref_aa=str(ref_aa or '').strip(),
                    ref_dys=str(ref_dys or '').strip(),
                    pedimento=str(pedimento or '').strip(),
                )
                op.save()
                created += 1
            except Exception as e:
                errors.append(f'Row {row_idx}: {e}')

        ops = WarehouseOperation.objects.filter(tenant=tenant).select_related(
            'customer', 'shipper', 'carrier', 'bundle_type')
        ops, en_historico = acotar_operaciones(request, customer_ops_filter(request.user, ops))
        ops = ops[:200]
        profile = get_profile(request.user)
        msg = _('%(cuantas)s operation(s) imported successfully.') % {'cuantas': created}
        if errors:
            msg += f' Errors: {"; ".join(errors[:3])}'
        return render(request, 'warehouse/partials/operations_table.html', {
            'operations': anotar_hilos(request.user, ops),
            'en_historico': en_historico,
            'import_success' if not errors else 'import_error': msg,
            'is_home': is_home(request.user), 'profile': profile,
        })
    except Exception as e:
        return HttpResponse(f'Import failed: {e}', status=500)


# ── IMPORT / EXPORT — CATALOG ─────────────────────────────────────────────────

@login_required
def catalog_layout(request):
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment
    except ImportError:
        return HttpResponse('openpyxl not installed.', status=500)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Catalog Import'

    headers = ['category', 'name', 'contact_email', 'phone', 'whatsapp', 'address', 'notes']
    notes_row = [
        'CUSTOMER / SHIPPER / CARRIER / BUNDLE_TYPE / CC_EMAIL',
        'Required', 'Optional, comma-separated', 'Optional',
        'Optional (+521XXXXXXXXXX)', 'Optional', 'Optional',
    ]
    hfont = Font(bold=True, color='FFFFFF')
    hfill = PatternFill('solid', fgColor='0F172A')
    for col, h in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=h)
        cell.font = hfont; cell.fill = hfill
        cell.alignment = Alignment(horizontal='center')
        ws.column_dimensions[cell.column_letter].width = max(len(h)+4, 20)

    ws.append(notes_row)
    for cell in ws[2]:
        cell.font = Font(italic=True, color='94a3b8')

    ws.append(['CUSTOMER', 'Example Corp', 'contact@example.com', '+5218001234567', '+5218001234567', '123 Main St', 'VIP client'])

    buf = BytesIO()
    wb.save(buf); buf.seek(0)
    resp = HttpResponse(buf.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    resp['Content-Disposition'] = 'attachment; filename="catalog_import_layout.xlsx"'
    return resp


@login_required
@require_POST
def catalog_import(request):
    tenant = get_tenant_or_404(request)
    profile = get_profile(request.user)
    if profile.is_customer():
        return HttpResponse(_('Permission denied.'), status=403)
    try:
        import openpyxl
    except ImportError:
        return HttpResponse('openpyxl not installed.', status=500)

    scope = _catalog_scope(request)
    f = request.FILES.get('import_file')
    if not f:
        return HttpResponse(_('No file.'), status=400)

    try:
        wb = openpyxl.load_workbook(f, data_only=True)
        ws = wb.active
        created = 0
        errors = []
        valid_cats = ['CUSTOMER','SHIPPER','CARRIER','BUNDLE_TYPE','TYPE_OP','CC_EMAIL']

        for row_idx, row in enumerate(ws.iter_rows(min_row=3, values_only=True), start=3):
            if not any(row): continue
            try:
                category, name, email, phone, whatsapp, address, notes = (list(row)+[None]*7)[:7]
                category = str(category or '').strip().upper()
                name     = str(name or '').strip()
                if not category or not name or category not in valid_cats:
                    errors.append(f'Row {row_idx}: invalid category or missing name')
                    continue
                # El Excel es la puerta de atrás del catálogo: sin esto, quien no
                # puede dar de alta un cliente desde el formulario lo da de alta
                # subiendo un archivo con la categoría escrita dentro.
                if not profile.can_edit_catalog(category):
                    errors.append(
                        f'Row {row_idx}: only an administrator can import {category} entries')
                    continue
                if not Catalog.objects.filter(category=category, name__iexact=name, tenant=tenant).exists():
                    Catalog.objects.create(
                        tenant=tenant,
                        category=category, name=name,
                        contact_email=str(email or '').strip(),
                        phone=str(phone or '').strip(),
                        whatsapp=str(whatsapp or '').strip(),
                        address=str(address or '').strip(),
                        notes=str(notes or '').strip(),
                    )
                    created += 1
            except Exception as e:
                errors.append(f'Row {row_idx}: {e}')

        msg = _('%(cuantas)s catalog entries imported.') % {'cuantas': created}
        if errors: msg += f' Errors: {"; ".join(errors[:3])}'
        key = 'import_success' if not errors else 'import_error'
        return render(request, 'warehouse/partials/catalog_table.html',
                      _catalog_table_context(request, tenant, scope, **{key: msg}))
    except Exception as e:
        return HttpResponse(f'Import failed: {e}', status=500)

# ── SAAS PLATFORM (nivel 1: fuera del scoping de tenant) ─────────────────────
#
# Este nivel no pasa por `get_tenant_or_404`: sus usuarios no pertenecen a
# ninguna empresa. El acceso se resuelve con `platform_role`, que devuelve
# 'admin', 'staff' o None.

def platform_role(user):
    """
    Nivel de plataforma de este usuario, o None si no tiene ninguno.

    El `is_superuser` de Django todavia abre esta puerta, pero solo mientras no
    haya un administrador de plataforma de verdad. En cuanto existe el primer
    `PlatformUser` con rol 'admin', la llave maestra deja de valer aqui y el
    acceso pasa a ser el que este modelo dice.

    La condicion es la que resuelve el huevo y la gallina sin poder dejar a
    nadie fuera: la pantalla que reparte este acceso solo la ve quien ya lo
    tiene, asi que hace falta una llave para crear al primero; y esa llave se
    retira sola en cuanto hay sucesor, en vez de quedarse ahi para siempre
    esperando a que alguien se acuerde. Si el sucesor se revoca, vuelve.
    """
    if not user.is_authenticated:
        return None
    acceso = PlatformUser.objects.filter(user=user).first()
    if acceso:
        return acceso.role
    if user.is_superuser and not PlatformUser.objects.filter(role='admin').exists():
        return 'admin'
    return None


def _es_admin_de_plataforma(user):
    return platform_role(user) == 'admin'


def _sin_permiso_de_plataforma(user, solo_admin=False):
    """
    Devuelve la respuesta de rechazo, o None si puede pasar.

    Se comprueban las dos cosas por separado porque casi todas las pantallas de
    plataforma las ve el soporte y solo algunas acciones son del administrador.
    """
    nivel = platform_role(user)
    if nivel is None:
        return HttpResponse(_('Permission denied.'), status=403)
    if solo_admin and nivel != 'admin':
        return HttpResponse(_('Only a platform administrator can do this.'), status=403)
    return None



# Formatos que reportlab sabe dibujar en un PDF y que un navegador enseña. El
# SVG queda fuera a proposito: reportlab no lo pinta sin una libreria aparte, y
# aceptarlo aqui daria un logo que se ve en la pantalla y desaparece en el
# documento, que es donde hace falta.
FORMATOS_DE_LOGO = ('.png', '.jpg', '.jpeg', '.gif')

# Tope del archivo. Un logo es una imagen pequeña; lo que llega de mas suele ser
# una foto sin recortar, y acaba en cada PDF que la empresa manda.
MAX_LOGO_MB = 2


from .dominios_de_correo import (  # noqa: E402
    revisar_remitente, dominio_de, VERIFICADO, NO_DADO_DE_ALTA, SIN_CONSULTAR)


def _mensaje_del_remitente(tenant, estado):
    """Lo que el operador lee tras revisar el dominio del remitente propio."""
    datos = {'nombre': tenant.name, 'correo': tenant.sender_email or '',
             'dominio': dominio_de(tenant.sender_email)}
    if not tenant.sender_email:
        return ''
    if estado == VERIFICADO:
        return _('Domain %(dominio)s is verified: notices from "%(nombre)s" '
                 'now go out from %(correo)s.') % datos
    if estado == NO_DADO_DE_ALTA:
        return _('Domain %(dominio)s is not added in Resend yet. Until it is '
                 'added and verified, notices from "%(nombre)s" keep going out '
                 'from the platform domain.') % datos
    if estado == SIN_CONSULTAR:
        return _('Could not check domain %(dominio)s with Resend. Notices from '
                 '"%(nombre)s" keep going out from the platform domain.') % datos
    return _('Domain %(dominio)s is not verified yet (Resend: %(estado)s). '
             'Notices from "%(nombre)s" keep going out from the platform '
             'domain until it is.') % dict(datos, estado=estado)


def _guardar_logo(tenant, archivo):
    """
    Guarda el logo de una empresa. Devuelve el error, o cadena vacia si fue bien.

    Devuelve el problema en vez de lanzarlo porque el alta de una empresa no
    puede fallar entera por el logo: si la imagen no sirve, la empresa queda
    creada -- con su administrador y su suscripcion -- y lo que se avisa es que
    el logo no se puso.
    """
    if archivo is None:
        return ''

    nombre = (archivo.name or '').lower()
    if not nombre.endswith(FORMATOS_DE_LOGO):
        return _('The logo was not saved: it has to be %(formatos)s.') % {
            'formatos': ', '.join(FORMATOS_DE_LOGO)}
    if archivo.size > MAX_LOGO_MB * 1024 * 1024:
        return _('The logo was not saved: it is over %(mb)s MB.') % {'mb': MAX_LOGO_MB}

    anterior = tenant.logo.name if tenant.logo else ''
    try:
        tenant.logo = archivo
        tenant.save(update_fields=['logo'])
    except Exception as e:
        logger.warning('No se pudo guardar el logo de %s: %s', tenant.name, e)
        return _('The logo was not saved: the storage did not respond.')

    # El anterior deja de estar referenciado por nadie: si se queda, el bucket
    # acumula un logo por cada cambio y ninguno se puede distinguir del vivo.
    if anterior and anterior != tenant.logo.name:
        try:
            tenant.logo.storage.delete(anterior)
        except Exception as e:
            logger.warning('Quedo un logo huerfano en %s: %s', anterior, e)
    return ''


@login_required
def platform_tenant_list(request):
    negado = _sin_permiso_de_plataforma(request.user)
    if negado:
        return negado
    es_admin = _es_admin_de_plataforma(request.user)

    msg = ''
    if request.method == 'POST':
        # Dar de alta una empresa es fabricar la llave de su administrador, y
        # desactivarla es cortarle el servicio: las dos son del administrador de
        # plataforma, no del soporte.
        if not es_admin:
            return HttpResponse(_('Only a platform administrator can do this.'), status=403)
        action = request.POST.get('action')

        if action == 'create':
            name          = request.POST.get('name', '').strip()
            subdomain_in  = request.POST.get('subdomain', '').strip()
            plan          = request.POST.get('plan', 'starter')
            billing_email = request.POST.get('billing_email', '').strip()
            # A donde contestan los clientes de esta empresa cuando reciben un
            # aviso suyo. Sin esto las respuestas caen en el buzon de la
            # plataforma, que nadie lee.
            reply_to_email = request.POST.get('reply_to_email', '').strip()
            # Su remitente propio, si tiene dominio. Se usa solo cuando Resend
            # lo da por verificado; se le pregunta justo despues del alta.
            sender_email = request.POST.get('sender_email', '').strip().lower()
            # La abreviatura con la que la casa firma sus estados: "Elab Ped -
            # DYSER". Se elige; recortar la razon social no sirve.
            short_name = request.POST.get('short_name', '').strip().upper()[:20]
            admin_username = request.POST.get('admin_username', '').strip()
            admin_password = request.POST.get('admin_password', '').strip()
            # El correo de recuperacion del administrador, que no es el de
            # facturacion de la empresa aunque a veces coincidan: uno lo lee
            # contabilidad y el otro abre una cuenta. Guardarlos en el mismo
            # campo seria dar acceso al sistema a quien solo pidio la factura.
            admin_email = request.POST.get('admin_email', '').strip()
            problema_correo = revisar_el_correo(admin_email)

            subdomain = re.sub(r'[^a-z0-9-]', '', slugify(subdomain_in or name))
            if not name:
                msg = _('Tenant name is required.')
            elif not subdomain:
                msg = _('Could not derive a valid subdomain from the name provided.')
            elif Tenant.objects.filter(subdomain=subdomain).exists():
                msg = _('Subdomain "%(subdominio)s" is already in use.') % {'subdominio': subdomain}
            elif admin_username and User.objects.filter(username=admin_username).exists():
                msg = _('Username "%(usuario)s" is already taken. The tenant was '
                        'NOT created — pick a different admin username.') % {
                            'usuario': admin_username}
            elif admin_username and problema_correo:
                # Se comprueba antes de crear nada, como el nombre de usuario:
                # una empresa creada a medias hay que borrarla a mano.
                msg = problema_correo
            else:
                tenant = Tenant.objects.create(
                    name=name, type='organization', subdomain=subdomain,
                    short_name=short_name,
                    is_active=True, plan=plan, billing_email=billing_email or None,
                    reply_to_email=reply_to_email or None,
                    sender_email=sender_email or None,
                )
                if sender_email:
                    msg_remitente = _mensaje_del_remitente(
                        tenant, revisar_remitente(tenant))
                else:
                    msg_remitente = ''
                # El logo sale en los reportes y etiquetas que la empresa manda
                # a sus clientes. Es opcional: sin el, los documentos llevan su
                # nombre en texto.
                error_logo = _guardar_logo(tenant, request.FILES.get('logo'))
                Subscription.objects.create(tenant=tenant, plan=plan)
                msg = _('Tenant "%(nombre)s" created (subdomain: %(subdominio)s).') % {
                    'nombre': name, 'subdominio': subdomain}
                # El aviso del logo va detras del de creacion y no delante: la
                # empresa quedo creada, que es lo primero que hay que leer.
                if error_logo:
                    msg += ' ' + error_logo
                if msg_remitente:
                    msg += ' ' + msg_remitente

                if admin_username and admin_password:
                    admin_user = User.objects.create_user(
                        username=admin_username, password=admin_password,
                        email=admin_email)
                    UserProfile.objects.create(
                        user=admin_user, tenant=tenant, role='admin',
                    )
                    msg += ' ' + _('Admin user "%(usuario)s" created for this '
                                   'tenant. Its password is not stored '
                                   'anywhere — hand it over now.') % {
                                       'usuario': admin_username}
                    if not admin_email:
                        msg += ' ' + _('Without a recovery email, only you can '
                                       'reset it.')

        elif action == 'set_logo':
            t = get_object_or_404(Tenant, pk=request.POST.get('tenant_id'))
            archivo = request.FILES.get('logo')
            if archivo is None and request.POST.get('quitar') == '1':
                if t.logo:
                    t.logo.delete(save=False)
                t.logo = None
                t.save(update_fields=['logo'])
                msg = _('The logo of "%(nombre)s" was removed.') % {'nombre': t.name}
            else:
                error_logo = _guardar_logo(t, archivo)
                msg = error_logo or (_('Logo of "%(nombre)s" updated.')
                                     % {'nombre': t.name})

        elif action == 'update':
            # Corregir un alta. Faltaba por completo: una empresa se creaba y
            # ya no habia forma de arreglarle el nombre, el plan ni el correo
            # de facturacion sin entrar al admin de Django.
            t = get_object_or_404(Tenant, pk=request.POST.get('tenant_id'))
            nombre   = request.POST.get('name', '').strip()
            plan     = request.POST.get('plan', t.plan)
            correo   = request.POST.get('billing_email', '').strip()
            responder = request.POST.get('reply_to_email', '').strip()
            remitente = request.POST.get('sender_email', '').strip().lower() or None
            corto    = request.POST.get('short_name', '').strip().upper()[:20]
            subdom_in = request.POST.get('subdomain', '').strip()
            subdominio = re.sub(r'[^a-z0-9-]', '', slugify(subdom_in)) if subdom_in else t.subdomain

            if not nombre:
                msg = _('Tenant name is required. Nothing was changed.')
            elif not subdominio:
                msg = _('Could not derive a valid subdomain. Nothing was changed.')
            elif Tenant.objects.filter(subdomain=subdominio).exclude(pk=t.pk).exists():
                msg = _('Subdomain "%(subdominio)s" is already in use. '
                        'Nothing was changed.') % {'subdominio': subdominio}
            else:
                cambio_subdominio = subdominio != t.subdomain
                anterior = t.subdomain
                t.name = nombre
                t.plan = plan
                t.billing_email = correo or None
                t.reply_to_email = responder or None
                t.subdomain = subdominio
                t.short_name = corto
                cambio_remitente = remitente != t.sender_email
                t.sender_email = remitente
                t.save(update_fields=['name', 'plan', 'billing_email',
                                      'reply_to_email', 'subdomain',
                                      'short_name', 'sender_email'])
                # Un remitente nuevo no hereda la verificacion del anterior: se
                # vuelve a preguntar a Resend antes de mandar nada con el.
                msg_remitente = ''
                if cambio_remitente:
                    estado = revisar_remitente(t)
                    if remitente:
                        msg_remitente = _mensaje_del_remitente(t, estado)

                # El plan vive en dos sitios -- la empresa y su suscripcion --
                # y hasta ahora solo coincidian porque el alta los escribia a la
                # vez. Editar uno solo los dejaba discordes, y la facturacion
                # lee el de la suscripcion.
                Subscription.objects.filter(tenant=t).update(plan=plan)

                msg = _('Tenant "%(nombre)s" updated.') % {'nombre': t.name}
                if msg_remitente:
                    msg += ' ' + msg_remitente
                if cambio_subdominio:
                    # Es la direccion por la que entra su gente: cambiarla no es
                    # un detalle de captura.
                    msg += (f' The subdomain changed from "{anterior}" to '
                            f'"{subdominio}" — anyone using the old address will '
                            f'no longer reach this company.')

        elif action == 'check_sender':
            # Volver a preguntar a Resend: tras agregar los registros DNS el
            # dominio tarda de minutos a horas en verificarse, y nadie va a
            # editar la ficha solo para que se revise.
            t = get_object_or_404(Tenant, pk=request.POST.get('tenant_id'))
            msg = _mensaje_del_remitente(t, revisar_remitente(t))

        elif action == 'toggle_active':
            tid = request.POST.get('tenant_id')
            t = get_object_or_404(Tenant, pk=tid)
            t.is_active = not t.is_active
            t.save(update_fields=['is_active'])
            msg = (_('Tenant "%(nombre)s" is now active.') if t.is_active
                   else _('Tenant "%(nombre)s" is now inactive.')) % {'nombre': t.name}

    # Las cantidades que hacen falta para saber como va cada empresa sin abrir
    # sus datos. Contar no es ver: el nivel de plataforma sigue sin alcanzar ni
    # una operacion, ni un documento, ni el nombre de un cliente.
    #
    # `user_count` cuenta solo a la gente de la casa. Antes contaba tambien a
    # los usuarios de los clientes, asi que una empresa con cuatro operarios y
    # treinta clientes aparecia con treinta y cuatro "usuarios" y ese numero no
    # respondia a ninguna pregunta.
    tenants = Tenant.objects.filter(type='organization').annotate(
        user_count=Count('users', distinct=True,
                         filter=~Q(users__role='customer')),
        customer_user_count=Count('users', distinct=True,
                                  filter=Q(users__role='customer')),
        customer_count=Count('catalog_entries', distinct=True,
                             filter=Q(catalog_entries__category='CUSTOMER',
                                      catalog_entries__active=True)),
        op_count=Count('operations', distinct=True),
    ).order_by('name')

    return render(request, 'warehouse/partials/platform_tenants.html', {
        'tenants': tenants, 'msg': msg,
        'platform_role': platform_role(request.user),
        'is_platform_admin': es_admin,
    })


@login_required
def platform_notifications(request):
    """
    La bitácora de envíos, para soporte.

    Es el trabajo diario del staff de plataforma y la razón principal por la que
    ese nivel existe: el caso real es «a este cliente no le llegan los correos»,
    y `NotificationLog` ya guarda el estado, el motivo y el destinatario de cada
    intento. Hasta ahora solo se veía desde el admin de Django, que exige
    `is_superuser`; o sea que para leer una bitácora había que entregar las
    llaves del sistema entero.

    Es de solo lectura para los dos niveles. No hay acciones: reenviar un aviso
    es cosa del operador de la empresa, desde el detalle de su operación.
    """
    negado = _sin_permiso_de_plataforma(request.user)
    if negado:
        return negado

    registros = (NotificationLog.objects
                 .select_related('tenant', 'customer', 'triggered_by')
                 .order_by('-created_at'))

    tenant_id = (request.GET.get('tenant') or '').strip()
    estado    = (request.GET.get('status') or '').strip()
    if tenant_id.isdigit():
        registros = registros.filter(tenant_id=int(tenant_id))
    if estado:
        registros = registros.filter(status=estado)

    return render(request, 'warehouse/partials/platform_notifications.html', {
        'registros': registros[:200],
        'tenants': Tenant.objects.order_by('name'),
        'tenant_id': tenant_id,
        'estado': estado,
        'estados': NotificationLog.STATUS_CHOICES,
        'platform_role': platform_role(request.user),
    })


@login_required
def platform_consumo(request):
    """
    Cuanto gasta cada empresa en WhatsApp y SMS, mes por mes.

    La cuenta de Twilio es de la plataforma: Twilio le cobra todo a ella, y
    con esta pantalla se ve cuanto corresponde a cada empresa antes de decidir
    como cobrarselo. Los dos niveles la ven; el boton solo trae de Twilio los
    precios que faltan, no cambia nada mas. Ver `costos_twilio.py`.
    """
    from . import costos_twilio
    negado = _sin_permiso_de_plataforma(request.user)
    if negado:
        return negado

    msg = ''
    if request.method == 'POST':
        con, sin, errores = costos_twilio.completar_costos()
        if errores == ['twilio_not_configured']:
            msg = _('Twilio is not configured, so there are no prices to fetch.')
        else:
            msg = _('Prices fetched: %(con)s. Still without price: %(sin)s. '
                    'Errors: %(err)s.') % {'con': con, 'sin': sin, 'err': len(errores)}

    hoy = timezone.localdate()
    mes = (request.GET.get('mes') or request.POST.get('mes') or '').strip()         or f'{hoy.year:04d}-{hoy.month:02d}'
    rango = costos_twilio.mes_de(mes)
    if rango is None:
        mes = f'{hoy.year:04d}-{hoy.month:02d}'
        rango = costos_twilio.mes_de(mes)
    filas, total = costos_twilio.consumo(*rango)

    return render(request, 'warehouse/partials/platform_consumo.html', {
        'filas': filas, 'total': total, 'mes': mes, 'msg': msg,
        'twilio_configurado': costos_twilio.configurado(),
        'platform_role': platform_role(request.user),
    })


@login_required
def platform_invoices(request):
    """
    Facturacion de la plataforma: quien pago, quien debe y quien va tarde.

    Lo que habia antes eran tres campos sueltos dentro de `Subscription`, que
    es una fila por empresa: cabia una sola factura por cliente y emitir la del
    mes borraba la del mes anterior. Esta pantalla es la primera vez que se
    puede facturar de verdad.

    **El soporte mira y el administrador actua.** El staff de plataforma ve el
    listado completo y el estado de cada empresa -que es lo que necesita para
    responder «¿este cliente esta al corriente?»- pero emitir, cobrar y
    cancelar son del administrador. Cada POST lo vuelve a comprobar: esconder
    los botones no es un permiso.
    """
    negado = _sin_permiso_de_plataforma(request.user)
    if negado:
        return negado
    es_admin = _es_admin_de_plataforma(request.user)

    msg = error = ''
    if request.method == 'POST':
        negado = _sin_permiso_de_plataforma(request.user, solo_admin=True)
        if negado:
            return negado
        msg, error = _accion_de_facturacion(request)

    facturas = Invoice.objects.select_related('tenant', 'emitida_por')

    tenant_id = (request.GET.get('tenant') or '').strip()
    estado    = (request.GET.get('status') or '').strip()
    if tenant_id.isdigit():
        facturas = facturas.filter(tenant_id=int(tenant_id))
    if estado == 'vencida':
        # No es un estado guardado: es pendiente con la fecha pasada.
        facturas = facturas.filter(estado=Invoice.PENDIENTE,
                                   vence_el__lt=timezone.localdate())
    elif estado:
        facturas = facturas.filter(estado=estado)

    return render(request, 'warehouse/partials/platform_invoices.html', {
        'facturas': facturas[:200],
        'resumen': _resumen_de_facturacion(),
        'tenants': Tenant.objects.filter(type='organization').order_by('name'),
        'tenant_id': tenant_id,
        'estado': estado,
        'estados': Invoice.ESTADOS,
        'hoy': timezone.localdate(),
        'vencimiento_sugerido': timezone.localdate() + timedelta(days=DIAS_DE_VENCIMIENTO),
        'mes_sugerido': timezone.localdate().strftime('%Y-%m'),
        'msg': msg, 'error': error,
        'platform_role': platform_role(request.user),
        'is_platform_admin': es_admin,
    })


def _accion_de_facturacion(request):
    """Ejecuta la accion del POST y devuelve (mensaje, error)."""
    accion = request.POST.get('action')

    if accion == 'emitir':
        return _emitir_factura(request)

    if accion == 'pagar':
        factura = get_object_or_404(Invoice, pk=request.POST.get('invoice_id'))
        try:
            factura.marcar_pagada(referencia=request.POST.get('referencia', ''))
        except ValueError as e:
            return '', str(e)
        return _('%(numero)s marked as paid.') % {'numero': factura.numero}, ''

    if accion == 'enviar':
        factura = get_object_or_404(Invoice, pk=request.POST.get('invoice_id'))
        if factura.estado == Invoice.CANCELADA:
            return '', _('A cancelled invoice is not sent to anyone.')
        enviado, detalle = notifications.enviar_factura(
            factura, triggered_by=request.user)
        if not enviado:
            return '', detalle
        return _('%(numero)s sent to %(destinatario)s.') % {
            'numero': factura.numero, 'destinatario': detalle}, ''

    if accion == 'cancelar':
        factura = get_object_or_404(Invoice, pk=request.POST.get('invoice_id'))
        motivo = (request.POST.get('motivo') or '').strip()
        if not motivo:
            # Cancelar deja el numero ocupado para siempre; que conste por que.
            return '', _('Cancelling an invoice needs a reason.')
        try:
            factura.cancelar(motivo)
        except ValueError as e:
            return '', str(e)
        return _('%(numero)s cancelled.') % {'numero': factura.numero}, ''

    return '', ''


def _emitir_factura(request):
    """
    Da de alta una factura nueva.

    El numero se aparta al final y dentro de la transaccion, ya validado todo
    lo demas: un numero apartado no vuelve, asi que gastarlo para acabar
    rechazando el formulario deja un hueco en la serie sin ninguna razon.
    """
    tenant_id = (request.POST.get('tenant_id') or '').strip()
    if not tenant_id.isdigit():
        return '', _('Choose the company being invoiced.')
    empresa = Tenant.objects.filter(pk=int(tenant_id), type='organization').first()
    if empresa is None:
        return '', _('That company does not exist.')

    monto = _monto_valido(request.POST.get('monto'))
    if monto is None:
        return '', _('The amount has to be a number greater than zero.')

    periodo = _periodo_del_mes(request.POST.get('periodo'))
    if periodo is None:
        return '', _('The period is not a valid month.')
    periodo_inicio, periodo_fin = periodo

    vence = _fecha_valida(request.POST.get('vence_el'))
    if vence is None:
        return '', _('The due date is not valid.')

    ya_existe = Invoice.objects.filter(
        tenant=empresa, periodo_inicio=periodo_inicio,
        estado__in=[Invoice.PENDIENTE, Invoice.PAGADA]).first()
    if ya_existe:
        # Duplicar el mes es el error caro: el cliente recibe dos cobros por lo
        # mismo. Se avisa y se deja pasar solo si lo confirma a proposito.
        if request.POST.get('confirmar_duplicado') != '1':
            return '', _('%(empresa)s already has invoice %(numero)s for that '
                         'period. Tick the box if you want to issue another '
                         'one anyway.') % {'empresa': empresa.name,
                                           'numero': ya_existe.numero}

    hoy = timezone.localdate()
    with transaction.atomic():
        factura = Invoice.objects.create(
            tenant=empresa,
            numero=Invoice.siguiente_numero(hoy.year),
            periodo_inicio=periodo_inicio, periodo_fin=periodo_fin,
            emitida_el=hoy, vence_el=vence,
            plan=empresa.plan or '',
            monto_usd=monto,
            notas=(request.POST.get('notas') or '').strip(),
            emitida_por=request.user,
        )
    return _('Invoice %(numero)s issued to %(empresa)s for %(monto)s USD.') % {
        'numero': factura.numero, 'empresa': empresa.name, 'monto': monto}, ''


def _monto_valido(texto):
    try:
        monto = Decimal((texto or '').strip().replace(',', ''))
    except (InvalidOperation, AttributeError):
        return None
    if monto <= 0:
        return None
    return monto.quantize(Decimal('0.01'))


def _periodo_del_mes(texto):
    """De `2026-08` a los dos extremos del mes."""
    try:
        anio, mes = (texto or '').split('-')
        inicio = date(int(anio), int(mes), 1)
    except (ValueError, TypeError):
        return None
    dias = calendar.monthrange(inicio.year, inicio.month)[1]
    return inicio, date(inicio.year, inicio.month, dias)


def _fecha_valida(texto):
    try:
        anio, mes, dia = (texto or '').split('-')
        return date(int(anio), int(mes), int(dia))
    except (ValueError, TypeError):
        return None


def _resumen_de_facturacion():
    """
    Lo que se lee de un vistazo: cobrado, por cobrar y atrasado.

    El vencido va aparte del pendiente aunque sea un subconjunto suyo, porque
    es la unica cifra que pide hacer algo hoy.
    """
    hoy = timezone.localdate()
    pendientes = Invoice.objects.filter(estado=Invoice.PENDIENTE)
    vencidas   = pendientes.filter(vence_el__lt=hoy)
    pagadas    = Invoice.objects.filter(estado=Invoice.PAGADA,
                                        emitida_el__year=hoy.year)

    def total(qs):
        return qs.aggregate(t=Sum('monto_usd'))['t'] or Decimal('0.00')

    return {
        'pendiente_total': total(pendientes), 'pendiente_cuenta': pendientes.count(),
        'vencido_total':   total(vencidas),   'vencido_cuenta':   vencidas.count(),
        'cobrado_total':   total(pagadas),    'cobrado_cuenta':   pagadas.count(),
        'anio': hoy.year,
    }


@login_required
@require_GET
def platform_invoice_pdf(request, pk):
    """
    El PDF de una factura, para descargarlo o reenviarlo por otro camino.

    Lo alcanzan los dos niveles de plataforma: el soporte no emite ni cobra,
    pero atiende al cliente que dice no haber recibido nada, y para eso tiene
    que poder abrir el documento del que se habla.

    Se genera al vuelo y no se guarda. Una factura ya no cambia despues de
    emitida -- monto y plan quedan congelados -- asi que el PDF de hoy y el de
    dentro de un año son el mismo documento, salvo el sello de estado, que es
    precisamente lo que interesa que este al dia.
    """
    negado = _sin_permiso_de_plataforma(request.user)
    if negado:
        return negado

    factura = get_object_or_404(Invoice.objects.select_related('tenant'), pk=pk)
    respuesta = HttpResponse(generar_pdf_factura(factura),
                             content_type='application/pdf')
    respuesta['Content-Disposition'] = f'inline; filename="{factura.numero}.pdf"'
    return respuesta


@login_required
def platform_users(request):
    """
    Quién administra el SaaS. Solo el administrador de plataforma.

    Repartir este acceso es lo más crítico que hay en el panel: quien lo tiene
    puede dar de alta empresas y nombrar a sus administradores. Por eso no se
    delega en el soporte.
    """
    negado = _sin_permiso_de_plataforma(request.user, solo_admin=True)
    if negado:
        return negado

    msg, msg_is_error = '', False

    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'create':
            uname = request.POST.get('username', '').strip()
            pwd   = request.POST.get('password', '').strip()
            rol   = request.POST.get('role', 'staff')
            # Aqui el correo pesa mas que en ninguna otra alta: por encima de un
            # administrador de plataforma no hay nadie que le reasigne la
            # contrasena, asi que sin correo la unica salida es entrar al
            # servidor a correr un comando. Es el caso que la recuperacion vino
            # a resolver.
            correo = request.POST.get('email', '').strip()
            problema_correo = revisar_el_correo(correo)
            roles_validos = [r for r, _ in PLATFORM_ROLE_CHOICES]
            if not uname or not pwd:
                msg, msg_is_error = _('Username and password are required.'), True
            elif rol not in roles_validos:
                msg, msg_is_error = _('Unknown platform role "%(rol)s".') % {'rol': rol}, True
            elif User.objects.filter(username=uname).exists():
                msg, msg_is_error = _('Username "%(usuario)s" is already taken.') % {'usuario': uname}, True
            elif problema_correo:
                msg, msg_is_error = problema_correo, True
            else:
                # Sin tenant y sin UserProfile a propósito: un usuario de
                # plataforma no pertenece a ninguna empresa, y es esa ausencia la
                # que hace que get_tenant_or_404 lo deje fuera de las pantallas
                # del tenant. Tampoco es superusuario: el admin de Django y los
                # datos de las empresas siguen siendo otra cosa.
                with transaction.atomic():
                    u = User.objects.create_user(username=uname, password=pwd,
                                                 email=correo)
                    PlatformUser.objects.create(user=u, role=rol)
                msg = _('Platform user "%(usuario)s" created as %(rol)s.') % {
                    'usuario': uname,
                    'rol': dict(PLATFORM_ROLE_CHOICES).get(rol, rol)}
                if not correo:
                    msg += ' ' + _('Without a recovery email, nobody can reset '
                                   'this password: there is no level above it.')

        elif action == 'update_role':
            pk  = request.POST.get('platform_user_id')
            rol = request.POST.get('role', 'staff')
            acceso = get_object_or_404(PlatformUser, pk=pk)
            roles_validos = [r for r, _ in PLATFORM_ROLE_CHOICES]
            if rol not in roles_validos:
                msg, msg_is_error = _('Unknown platform role "%(rol)s".') % {'rol': rol}, True
            elif acceso.user == request.user:
                # Quitarse a uno mismo el nivel de administrador deja el panel
                # sin quien lo administre si es el único que queda.
                msg, msg_is_error = _('You cannot change your own platform role.'), True
            else:
                acceso.role = rol
                acceso.save(update_fields=['role'])
                msg = _('"%(usuario)s" is now %(rol)s.') % {
                    'usuario': acceso.user.username, 'rol': rol}

        elif action == 'revoke':
            pk = request.POST.get('platform_user_id')
            acceso = get_object_or_404(PlatformUser, pk=pk)
            if acceso.user == request.user:
                msg, msg_is_error = _('You cannot revoke your own platform access.'), True
            else:
                nombre = acceso.user.username
                # Se retira el acceso, no se borra la persona: el usuario sigue
                # existiendo y puede tener historial asociado.
                acceso.delete()
                msg = _('Platform access revoked for "%(nombre)s".') % {'nombre': nombre}

    return render(request, 'warehouse/partials/platform_users.html', {
        'accesos': PlatformUser.objects.select_related('user').all(),
        'roles': PLATFORM_ROLE_CHOICES,
        'msg': msg, 'msg_is_error': msg_is_error,
        # Los superusuarios de Django no figuran en esta lista y conviene que se
        # vean: mientras no haya ningun administrador aqui, entran al panel; y
        # tengan o no acceso, siguen abriendo el admin de Django con los datos
        # de todas las empresas.
        'superusuarios': User.objects.filter(is_superuser=True).order_by('username'),
        'llave_maestra_activa': not PlatformUser.objects.filter(role='admin').exists(),
    })


@login_required
def platform_dashboard(request):
    """
    La pantalla del nivel de plataforma, aparte del tablero de las empresas.

    Tiene que ser una pagina propia y no una pestana mas: sus usuarios no
    pertenecen a ninguna empresa, asi que `dashboard` les responderia 404 al
    no encontrarles tenant. Que ese 404 exista es justo la garantia de que un
    usuario de plataforma no alcanza los datos de nadie.
    """
    negado = _sin_permiso_de_plataforma(request.user)
    if negado:
        return negado

    return render(request, 'warehouse/platform.html', {
        'platform_role': platform_role(request.user),
        'is_platform_admin': _es_admin_de_plataforma(request.user),
        # Quien ademas pertenece a una empresa puede volver a su tablero.
        'tiene_empresa': UserProfile.objects.filter(
            user=request.user, tenant__isnull=False).exists(),
    })


# ── EL HILO DE LA OPERACION ───────────────────────────────────────────────────

# Lo mas largo que se acepta en un mensaje. No es una regla de negocio, es un
# tope para que un pegado accidental no llene la pantalla ni la base.
MENSAJE_MAX = 4000

# Cuantos archivos caben en un mensaje y cuanto puede pesar cada uno.
#
# El tope de archivos no es tecnico: es para que el hilo siga siendo una
# conversacion. Quien tiene que subir veinte fotos de una tarima esta haciendo
# un expediente, y para eso esta el panel Digital, que ademas deja ordenarlas.
#
# El de tamano si lo es: el archivo se lee para subirlo al bucket, y varios
# videos a la vez en un plan chico es la forma rapida de quedarse sin memoria.
ADJUNTOS_MAX    = 5
ADJUNTO_MAX_MB  = 25


def lado_en_el_hilo(user):
    """
    En nombre de quien habla este usuario, o None si no le toca hablar.

    No es "quien eres" sino "de que lado escribes": del lado de la empresa
    contesta el operador del turno, sea staff o administrador, y del lado del
    cliente cualquiera de las personas que ese cliente tenga dadas de alta.
    Quien no tiene rol -el perfil vacio que devuelve get_profile- no escribe.
    """
    profile = get_profile(user)
    if profile.is_customer():
        return LADO_CLIENTE
    if profile.is_operator():
        return LADO_TENANT
    return None


def anotar_hilos(user, operaciones):
    """
    Le cuelga a cada operacion del listado si tiene hilo y cuantos mensajes
    sin leer le quedan a quien mira.

    Va en dos consultas y no en una por fila a proposito: el listado trae hasta
    doscientas operaciones, y preguntarle a cada una serian cuatrocientas
    consultas para pintar una tabla.

    Devuelve la lista ya anotada. El indicador es lo que hace que el hilo
    exista de verdad: sin el, un mensaje del cliente solo se descubre abriendo
    la operacion que a nadie se le ocurre abrir.
    """
    ops = list(operaciones)
    if not ops:
        return ops

    ids = [op.pk for op in ops]
    con_hilo = set(Conversation.objects.filter(operation_id__in=ids)
                   .values_list('operation_id', flat=True))

    # Hasta donde leyo *este* usuario cada hilo. Sin marca, todo lo del otro
    # lado cuenta como nuevo, que es lo que hace visible el primer mensaje.
    leido_hasta = ConversationRead.objects.filter(
        conversation=OuterRef('conversation'), user=user).values('last_read_at')[:1]
    pendientes = (Message.objects
                  .filter(conversation__operation_id__in=ids)
                  .exclude(author_id=user.pk)
                  .annotate(leido_hasta=Subquery(leido_hasta))
                  .filter(Q(leido_hasta__isnull=True) |
                          Q(created_at__gt=F('leido_hasta')))
                  .values('conversation__operation_id')
                  .annotate(n=Count('pk')))
    conteo = {fila['conversation__operation_id']: fila['n'] for fila in pendientes}

    for op in ops:
        op.tiene_hilo = op.pk in con_hilo
        op.sin_leer = conteo.get(op.pk, 0)
    return anotar_candados(ops)


def anotar_candados(operaciones):
    """
    El candado de la casilla de cada fila de Operaciones.

    Una fila que ya va en un cruce vivo, o que ya salio de bodega, no se puede
    marcar: si se dejara, quien marca veinte y manda a cruce se entera en la
    pantalla siguiente de que tres no podian ir, y vuelve a empezar. El
    candado lo dice antes, en la fila, con su por que en el titulo.

    `op.candado` queda vacio cuando la fila se puede marcar. Es la misma regla
    que `_libres_del_cliente`: entrada, en bodega, y en ninguna tarea que no
    este cancelada.
    """
    ops = list(operaciones)
    if not ops:
        return ops
    en_cruce = dict(CrossingTaskItem.objects
                    .filter(operation_id__in=[op.pk for op in ops])
                    .exclude(task__estado=CrossingTask.CANCELADA)
                    .values_list('operation_id', 'task__custom_id'))
    for op in ops:
        if op.pk in en_cruce:
            op.candado = _('Already in crossing %(t)s') % {'t': en_cruce[op.pk]}
        elif op.operation_type != 'ENTRY':
            op.candado = _('It is not a warehouse entry: it cannot cross')
        elif op.status == 'Released Goods':
            op.candado = _('It already left the warehouse')
        else:
            op.candado = ''
    return ops


def hilos_pendientes(user, tenant):
    """
    Las operaciones que ese usuario puede ver y sobre las que le han escrito
    algo que todavia no ha leido, lo nuevo primero.

    Es la misma cuenta que hace `anotar_hilos` pero al reves: alli la pregunta
    es "de estas doscientas filas, cuales tienen aviso", y aqui es "de todo el
    almacen, cuales me estan esperando". Hacen falta las dos porque la tabla
    trae doscientas operaciones ordenadas por fecha: un mensaje sobre una carga
    de hace tres meses enciende un aviso en una fila que nadie tiene a la vista.

    Se ordena por el ultimo mensaje y no por la fecha de la operacion, porque
    lo que se busca aqui es la conversacion viva, no la carga reciente.
    """
    if lado_en_el_hilo(user) is None:
        return WarehouseOperation.objects.none()

    # Se parte de los mensajes y no de las conversaciones a proposito: un
    # `exclude` sobre los mensajes de un hilo descarta el hilo entero en cuanto
    # el usuario haya escrito una vez en el, que es justo el caso normal --
    # nadie responde y luego deja de tener mensajes pendientes ahi.
    leido_hasta = ConversationRead.objects.filter(
        conversation=OuterRef('conversation'), user=user).values('last_read_at')[:1]
    con_pendientes = (Message.objects
                      .filter(conversation__tenant=tenant)
                      .exclude(author_id=user.pk)
                      .annotate(leido_hasta=Subquery(leido_hasta))
                      .filter(Q(leido_hasta__isnull=True) |
                              Q(created_at__gt=F('leido_hasta')))
                      .values('conversation__operation_id'))

    ops = WarehouseOperation.objects.filter(
        tenant=tenant, pk__in=con_pendientes).select_related(
        'customer', 'shipper', 'carrier', 'bundle_type', 'created_by')
    return customer_ops_filter(user, ops).order_by(
        '-conversation__last_message_at')


def resumen_sin_leer(user, tenant):
    """
    Cuantos mensajes sin leer tiene esta persona y en cuantas operaciones.

    Va en una sola consulta agregada y sin tope: el numero del contador global
    tiene que ser el de todo lo que le espera, no el de las quinientas
    operaciones que quepan en una pantalla. Un contador que dice "3" cuando hay
    doce miente peor que no estar.
    """
    if lado_en_el_hilo(user) is None:
        return {'mensajes': 0, 'operaciones': 0}

    visibles = customer_ops_filter(user, WarehouseOperation.objects.filter(
        tenant=tenant, conversation__isnull=False))
    leido_hasta = ConversationRead.objects.filter(
        conversation=OuterRef('conversation'), user=user).values('last_read_at')[:1]
    pendientes = (Message.objects
                  .filter(conversation__operation__in=visibles)
                  .exclude(author_id=user.pk)
                  .annotate(leido_hasta=Subquery(leido_hasta))
                  .filter(Q(leido_hasta__isnull=True) |
                          Q(created_at__gt=F('leido_hasta'))))
    cuenta = pendientes.aggregate(
        mensajes=Count('pk'),
        operaciones=Count('conversation_id', distinct=True))
    return {'mensajes': cuenta['mensajes'] or 0,
            'operaciones': cuenta['operaciones'] or 0}


def _operacion_del_hilo(request, pk):
    """
    La operacion cuyo hilo se pide, comprobando que quien lo pide pueda verla.

    Devuelve (operacion, respuesta_de_error). Es el mismo criterio que
    `operation_detail` -el tenant del request y, si mira un cliente, solo sus
    operaciones-, porque quien puede abrir el expediente puede leer lo que se
    conversa sobre el, y quien no, no.
    """
    tenant = get_tenant_or_404(request)
    op = get_object_or_404(WarehouseOperation, pk=pk, tenant=tenant)
    if not customer_can_access_op(request.user, op):
        return None, HttpResponse(_('Permission denied.'), status=403)
    if lado_en_el_hilo(request.user) is None:
        return None, HttpResponse(_('Permission denied.'), status=403)
    return op, None


def _pintar_hilo(request, op, error=''):
    """
    El hilo tal como se ve, y de paso lo da por leido.

    Marcar la lectura aqui y no en una llamada aparte es lo correcto: esta
    vista es la que refresca el panel cada pocos segundos mientras alguien lo
    tiene abierto, asi que pedirla *es* estar mirandolo. Cuando el panel se
    cierra deja de pedirse y lo que llegue despues vuelve a contar como nuevo.
    """
    hilo = getattr(op, 'conversation', None)
    mensajes = []
    if hilo:
        # `prefetch_related` y no una consulta por mensaje: el panel se repinta
        # cada diez segundos mientras alguien lo mira.
        mensajes = list(hilo.messages.select_related('author')
                        .prefetch_related('adjuntos'))
        # Cada mensaje se firma con la empresa de su lado y la persona que lo
        # escribio. La empresa sale del lado, que ya esta guardado; el nombre de
        # la persona esta congelado en el mensaje desde que se escribio.
        firmas = _firmas_del_hilo(op)
        for m in mensajes:
            m.firma = _firmar(firmas.get(m.side, ''), m.author_name)
        hilo.marcar_leida(request.user)
    return render(request, 'warehouse/partials/chat_messages.html', {
        'operation': op,
        'mensajes': mensajes,
        'mi_lado': lado_en_el_hilo(request.user),
        'error': error,
    })


@login_required
def operation_chat(request, pk):
    """El hilo de una operacion. La pide el panel al abrirse y cada refresco."""
    op, negado = _operacion_del_hilo(request, pk)
    if negado:
        return negado
    return _pintar_hilo(request, op)


@login_required
@require_POST
def operation_chat_send(request, pk):
    """
    Escribe un mensaje en el hilo.

    El hilo se crea aqui, con el primer mensaje: una operacion sobre la que
    nadie ha dicho nada no necesita una fila esperando por si acaso.
    """
    op, negado = _operacion_del_hilo(request, pk)
    if negado:
        return negado

    cuerpo = (request.POST.get('body') or '').strip()
    archivos = request.FILES.getlist('adjuntos')

    # Un mensaje puede ser solo un archivo: mandar una foto de la etiqueta sin
    # escribir nada es una respuesta completa. Lo que no puede es estar vacio
    # del todo.
    if not cuerpo and not archivos:
        return _pintar_hilo(request, op,
                            error=_('Write a message or attach a file.'))
    if len(cuerpo) > MENSAJE_MAX:
        return _pintar_hilo(request, op,
                            error=_('A message cannot go over %(maximo)s '
                                    'characters.') % {'maximo': MENSAJE_MAX})
    if len(archivos) > ADJUNTOS_MAX:
        return _pintar_hilo(request, op, error=(
            _('No more than %(maximo)s files per message. For a complete '
              'file use the Digital panel.') % {'maximo': ADJUNTOS_MAX}))
    grande = next((f for f in archivos if f.size > ADJUNTO_MAX_MB * 1024 * 1024), None)
    if grande:
        return _pintar_hilo(request, op, error=(
            _('"%(archivo)s" is over %(mb)s MB. Large files go through the '
              'Digital panel.') % {'archivo': grande.name,
                                   'mb': ADJUNTO_MAX_MB}))

    lado = lado_en_el_hilo(request.user)
    hilo, _creado = Conversation.objects.get_or_create(
        operation=op, defaults={'tenant': op.tenant})

    ahora = timezone.now()
    mensaje = Message.objects.create(
        conversation=hilo,
        author=request.user,
        author_name=_nombre_visible(request.user),
        side=lado,
        body=cuerpo,
    )

    # Los adjuntos entran al expediente digital como cualquier otro documento y
    # solo se marcan con el mensaje del que vinieron. Van despues de crear el
    # mensaje porque necesitan su clave.
    #
    # Que la subida falle no puede tumbar la peticion. El archivo viaja al
    # bucket, que esta al otro lado de la red: un corte, una lentitud o un
    # rechazo del almacenamiento son cosas que pasan, y un 500 ahi le borraria
    # al operador lo que acababa de escribir sin decirle por que. Lo que se dijo
    # se queda escrito y el aviso explica que el archivo no subio.
    fallo_al_subir = ''
    try:
        guardar_en_expediente(op, archivos, request.user, mensaje=mensaje)
    except Exception:
        logger.exception('No se pudo guardar un adjunto del hilo de %s', op.custom_id)
        fallo_al_subir = _('Your message was sent, but the file could not be '
                           'uploaded. Try again from the Digital panel.')
    hilo.last_message_at = ahora
    hilo.save(update_fields=['last_message_at'])

    # Quien escribe ya leyo todo lo anterior, incluido lo que acaba de mandar.
    hilo.marcar_leida(request.user, ahora)

    # El aviso sale fuera de la peticion. Iba dentro, y con el correo caido
    # costaba diez segundos justos por mensaje: el hilo no se repintaba hasta
    # que el servidor de correo terminaba de no contestar. Aqui nadie mira el
    # resultado del envio -- para eso esta la bitacora de avisos --, asi que
    # esperarlo solo servia para dejar la pantalla quieta.
    notifications.en_segundo_plano(
        notifications.avisar_mensaje_nuevo, hilo, lado,
        mensaje=mensaje, triggered_by=request.user)

    return _pintar_hilo(request, op, error=fallo_al_subir)


def _nombre_visible(user):
    """
    Como se firma un mensaje. El nombre completo si lo hay, y si no el usuario.
    """
    completo = (user.get_full_name() or '').strip()
    return completo or user.username


def _firmas_del_hilo(op):
    """
    Con que nombre de empresa firma cada lado en esta operacion.

    Un mensaje firmado solo con el nombre de usuario -`custtes1`- no le dice
    nada a quien lo lee del otro lado: lo que necesita saber primero es si le
    escribe su almacen o su cliente, y solo despues quien en concreto.

    No se guarda en el mensaje porque no hace falta: el lado ya esta guardado, y
    de el salen la empresa y el cliente de la operacion. Si manana la empresa se
    cambia el nombre, los mensajes viejos pasan a mostrar el nuevo, que es lo
    correcto -- es la misma empresa.
    """
    cliente = notifications.resolve_customer(op)
    del_cliente = cliente.name if cliente else op.get_customer_display()
    return {
        LADO_TENANT:  nombre_corto(op.tenant.name if op.tenant else 'WMS'),
        LADO_CLIENTE: nombre_corto(del_cliente),
    }


def _firmar(organizacion, autor):
    """La empresa primero y la persona despues, que es el orden en que se leen."""
    partes = [p for p in (organizacion, autor) if p]
    return ' · '.join(partes) or '—'


@login_required
@require_GET
def resumen_de_vencidas(request):
    """
    Cuantas entradas se pasaron de su plazo, para poner el contador al dia sin
    recargar la pantalla.

    El numero se calculaba solo al cargar el tablero y no lo refrescaba nadie,
    asi que cambiar el plazo de un cliente guardaba bien el dato y dejaba el
    contador diciendo lo de antes -- y lo mismo pasaba al capturar la salida que
    libera una entrada, que es lo que mas veces al dia cambia esta cuenta.

    No va en el latido de los avisos de chat a proposito: esto recorre las
    entradas sin liberar de la empresa, asi que se pregunta cuando algo pudo
    cambiarlo y no cada treinta segundos.
    """
    tenant = get_tenant_or_404(request)
    return JsonResponse(resumen_de_alertas(request.user, tenant))


@login_required
@require_GET
def chat_badges(request):
    """
    Cuantos mensajes sin leer tiene cada hilo, para refrescar los avisos de la
    tabla sin recargar la pantalla.

    La tabla se pinta una vez y se queda quieta: sin esto, un mensaje que llega
    no se ve hasta que alguien recarga, y el aviso de un hilo recien leido sigue
    encendido hasta la recarga siguiente. Recargar la tabla entera cada pocos
    segundos no es opcion -- son doscientas filas, un scroll horizontal a mano y
    varios menus abiertos -- asi que solo viajan los numeros.

    Devuelve unicamente las operaciones que quien pregunta puede ver y que ya
    tienen hilo; las demas no tienen nada que encender.
    """
    tenant = get_tenant_or_404(request)
    if lado_en_el_hilo(request.user) is None:
        return JsonResponse({'hilos': {}, 'mensajes': 0, 'operaciones': 0})

    ops = WarehouseOperation.objects.filter(
        tenant=tenant, conversation__isnull=False)
    ops = customer_ops_filter(request.user, ops)[:500]
    anotadas = anotar_hilos(request.user, ops)
    # El total viaja con los avisos de fila porque los dos caducan a la vez: el
    # momento en que un aviso se apaga es el mismo en que el contador global
    # baja, y pedirlos por separado los deja discrepando entre peticiones.
    datos = resumen_sin_leer(request.user, tenant)
    return JsonResponse({
        'hilos': {str(op.pk): op.sin_leer for op in anotadas},
        'mensajes':    datos['mensajes'],
        'operaciones': datos['operaciones'],
    })


@login_required
@require_GET
def operations_unread(request):
    """
    La tabla de operaciones, acotada a las que tienen mensajes sin leer.

    Es a donde lleva el contador global. Sin esto el contador seria un numero
    sin destino: diria que hay cuatro mensajes esperando y dejaria al operador
    buscandolos a mano por doscientas filas ordenadas por fecha.

    No aparta las que se acaban de leer mientras se mira: la lista se pide una
    vez y se queda quieta, asi que abrir un hilo desde aqui no hace desaparecer
    la fila bajo el raton. El contador de arriba si baja, que es donde se
    espera ver el efecto.
    """
    tenant = get_tenant_or_404(request)
    profile = get_profile(request.user)

    # `hilos_pendientes` es quien decide que filas entran; `anotar_hilos` solo
    # les pone su numero. No se vuelve a filtrar aqui a proposito: si algun dia
    # los dos criterios divergieran, una fila con el ambar apagado se ve y se
    # entiende, mientras que una fila que desaparece no deja rastro de nada.
    ops = list(hilos_pendientes(request.user, tenant)[:200])
    anotadas = anotar_hilos(request.user, ops)

    return render(request, 'warehouse/partials/operations_table.html', {
        'operations': anotadas,
        'is_home':    is_home(request.user),
        'profile':    profile,
        'solo_sin_leer': True,
    })


# ── COMO QUIERE VER LA PANTALLA CADA QUIEN ────────────────────────────────────
# El tema y el idioma se guardan en el perfil, no solo en el navegador: quien
# los cambia espera encontrarlos puestos al entrar desde otra computadora. El
# navegador guarda ademas su copia para que la pantalla no de un fogonazo
# blanco antes de que llegue la respuesta.


@login_required
@require_POST
def cambiar_tema(request):
    """
    Guarda el tema que acaba de elegir el usuario.

    Responde vacio a proposito: el cambio ya lo hizo la pantalla al pulsar, y
    esto solo lo apunta para la proxima vez. Si falla, el usuario sigue viendo
    el tema que pidio; perder la preferencia al cambiar de computadora es mejor
    que devolverle la pantalla al color de antes sin explicacion.
    """
    tema = request.POST.get('tema', '').strip()
    if tema not in dict(UserProfile.THEME_CHOICES):
        return HttpResponse(status=400)
    perfil = get_profile(request.user)
    if perfil:
        perfil.theme = tema
        perfil.save(update_fields=['theme'])
    return HttpResponse('')


@login_required
@require_POST
def cambiar_columnas(request):
    """
    Guarda que grupos de columnas escondio el usuario en la tabla de Operaciones.

    Como el tema, responde vacio: la pantalla ya escondio las columnas al
    pulsar, y esto solo lo apunta para la proxima vez que se pinte la tabla.
    Un nombre que no es de ningun grupo se descarta en vez de rechazar todo.
    """
    pedidos = request.POST.get('ocultas', '').split(',')
    ocultas = [g for g in UserProfile.GRUPOS_DE_COLUMNAS if g in pedidos]
    perfil = get_profile(request.user)
    if perfil:
        perfil.columnas_ocultas = ','.join(ocultas)
        perfil.save(update_fields=['columnas_ocultas'])
    return HttpResponse('')


@require_POST
def cambiar_idioma(request):
    """
    Guarda el idioma y lo deja puesto en la sesion.

    Las dos cosas hacen falta: la cookie es lo que lee `LocaleMiddleware` en la
    peticion siguiente --Django ya no guarda el idioma en la sesion--, y el
    perfil es lo que hace que el idioma siga puesto dentro de un mes en otro
    navegador, que es donde la cookie ya no esta.

    A diferencia del tema, esto no exige haber entrado: el mismo selector esta
    en la pantalla de login, que es anterior a saber quien eres. Quien todavia
    no ha entrado se lleva la cookie y nada mas; el perfil se apunta cuando hay
    a quien apuntarselo. Es tambien lo que hace que el idioma elegido para leer
    el login siga puesto en la pantalla de despues.
    """
    idioma = request.POST.get('idioma', '').strip()
    if idioma not in dict(UserProfile.LANGUAGE_CHOICES):
        return HttpResponse(status=400)
    if request.user.is_authenticated:
        perfil = get_profile(request.user)
        if perfil:
            perfil.language = idioma
            perfil.save(update_fields=['language'])
    respuesta = HttpResponse('')
    if idioma:
        respuesta.set_cookie(settings.LANGUAGE_COOKIE_NAME, idioma,
                             max_age=settings.LANGUAGE_COOKIE_AGE)
    else:
        # Sin idioma elegido manda el navegador: borrar la cookie es lo que
        # devuelve esa decision al `Accept-Language`.
        respuesta.delete_cookie(settings.LANGUAGE_COOKIE_NAME)
    return respuesta


# ═══════════════════════════════════════════════════════════════════════════
#  ARMAR PEDIMENTOS
# ═══════════════════════════════════════════════════════════════════════════
#
# La pantalla donde se reparte la mercancia en pedimentos. Cuelga del cliente y
# no de una tarea de cruce: un pedimento se elabora y se manda a revision con
# solo la llegada y la factura comercial, sin que exista ninguna tarea
# programada. Por eso esta pantalla se abre desde el dia que llega la
# mercancia, y el dia de cruce se decide cuando se decida.
#
# Lo que se reparte son bultos y no operaciones. Una entrada de dos pallets
# puede quedar partida entre dos pedimentos, y dos entradas pueden caer en uno.
# `PedimentoBundle` guarda esos renglones; aqui solo se cuentan.


def _bultos_repartidos(operaciones):
    """Cuantos bultos de cada operacion ya estan dentro de algun pedimento."""
    filas = (PedimentoBundle.objects
             .filter(operation__in=operaciones)
             .values('operation_id')
             .annotate(total=Sum('bultos')))
    return {f['operation_id']: f['total'] for f in filas}




def _contexto_de_pedimentos(request, cliente_pk=None, error=None, intento=None,
                            solo=None):
    """
    Todo lo que necesita la pantalla de armar pedimentos.

    Va aparte de la vista porque las acciones que fallan -- el candado del
    agente aduanal, sobre todo -- tienen que repintar **esta misma pantalla**
    con el aviso dentro. Devolver un fragmento suelto dejaba al usuario en una
    pagina en blanco con una frase: el mensaje era el correcto y la pantalla
    era inservible, que es la peor combinacion.
    """
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)

    clientes = Catalog.objects.filter(
        tenant=tenant, category='CUSTOMER', active=True).order_by('name')

    # Un usuario de cliente solo ve lo suyo, con el mismo criterio que el resto
    # de las pantallas: la llave la da el perfil, no el parametro de la URL.
    if profile.is_customer():
        clientes = clientes.filter(pk=getattr(profile.customer, 'pk', None))
        cliente = clientes.first()
    else:
        pedido = cliente_pk if cliente_pk is not None else request.GET.get('customer')
        cliente = clientes.filter(pk=pedido).first() if pedido else None

    contexto = {
        'clientes': clientes,
        'cliente': cliente,
        'profile': profile,
        'puede_editar': not profile.is_customer(),
        'is_home': profile.is_home(),
        'aduanas': sorted(pedimentos.ADUANAS.items()),
        'error': error,
        # Lo que se acababa de teclear cuando el candado lo rechazo. Vuelve a
        # la pantalla porque lo que hay que hacer con un numero rechazado es
        # mirarlo y corregir un digito, no acordarse de el y escribirlo entero
        # otra vez.
        'intento': intento or {},
    }
    if cliente is None:
        return contexto

    lista = (Pedimento.objects
             .filter(tenant=tenant, customer=cliente)
             .select_related('revisado_por')
             .prefetch_related('renglones__operation__shipper',
                               'renglones__operation__bundle_type',
                               'cambios__usuario')
             .order_by('orden'))

    # Desde un renglon de la tarea de cruce se entra a **ese** pedimento y a
    # nada mas: `solo` lo dice. Los demas del cliente -- y sobre todo los
    # pagados de cruces viejos -- no tienen nada que hacer en una tarea nueva,
    # y enseñarlos obliga a buscar el bueno entre todos.
    solo = str(solo if solo is not None else request.GET.get('solo', ''))
    if solo.isdigit():
        lista = lista.filter(pk=solo)
        contexto['solo'] = int(solo)
    # Sin `solo`, la casa tampoco ve los pagados: esto es para armar el cruce
    # que viene. El cliente sigue viendo los suyos: para el es su lista.
    elif not profile.is_customer():
        lista = lista.exclude(estado=Pedimento.PAGADO)

    # Los embarques del cliente que todavia estan en bodega. Son los unicos que
    # se pueden repartir: lo que ya salio no se mete en un pedimento nuevo.
    embarques = (WarehouseOperation.objects
                 .filter(tenant=tenant, customer=cliente, operation_type='ENTRY')
                 .select_related('shipper', 'bundle_type', 'warehouse', 'location')
                 .order_by('-date', '-created_at'))
    embarques = [op for op in embarques if op.status != 'Released Goods']

    repartidos = _bultos_repartidos(embarques)
    sin_repartir = []
    for op in embarques:
        total = op.bundle_qty or 0
        dentro = repartidos.get(op.pk, 0)
        if total - dentro > 0:
            op.bultos_sueltos = total - dentro
            op.bultos_dentro  = dentro
            sin_repartir.append(op)

    # Con un pedimento solo, lo que se le puede asignar son los bultos que les
    # quedan libres a sus propios embarques, no los pedidos de otros cruces.
    if 'solo' in contexto:
        suyas = {r.operation_id for p in lista for r in p.renglones.all()}
        sin_repartir = [op for op in sin_repartir if op.pk in suyas]

    # La aduana y el agente aduanal no se eligen: salen del numero del primer
    # pedimento que los tenga. Se enseñan arriba como informacion, para que se
    # vea de que agente es este grupo sin que nadie tenga que abrirlo.
    aduana = patente = ''
    for p in lista:
        if p.tiene_numero:
            aduana, patente = p.aduana, p.patente
            break

    # Cada pedimento llega a la plantilla con sus ranuras ya montadas y con la
    # lista de lo que le falta. Se hace aqui y no en la plantilla porque el
    # boton de enviar a revision tiene que decir **que** falta, y una plantilla
    # que calcula eso a base de `{% if %}` deja de poder explicarlo.
    etiquetas = dict(PedimentoDocument.RANURAS)
    # Cuales ranuras hay y cuales son obligatorias lo configura el tenant.
    configuradas = RanuraDePedimento.de_envio(get_tenant_or_404(request))
    del_cliente = RanuraDePedimento.del_cliente(get_tenant_or_404(request))
    for ped in lista:
        cajones = ped.documentos_por_ranura()
        ped.ranuras_envio = []
        for r in configuradas:
            ped.ranuras_envio.append(
                (r.clave, r.etiqueta, cajones.get(r.clave, []), r.obligatoria))
            # La de fotos de series aparece o no aparece segun la mercancia, y
            # cuando aparece es porque hace falta: va tras la carta 318.
            if r.clave == PedimentoDocument.CARTA_318                     and ped.necesita_fotos_de_series:
                ped.ranuras_envio.append(
                    (PedimentoDocument.FOTOS_SERIES,
                     etiquetas[PedimentoDocument.FOTOS_SERIES],
                     cajones.get(PedimentoDocument.FOTOS_SERIES, []), True))
        if ped.necesita_fotos_de_series and not any(
                c == PedimentoDocument.FOTOS_SERIES for c, *_ in ped.ranuras_envio):
            ped.ranuras_envio.append(
                (PedimentoDocument.FOTOS_SERIES,
                 etiquetas[PedimentoDocument.FOTOS_SERIES],
                 cajones.get(PedimentoDocument.FOTOS_SERIES, []), True))
        ped.ranuras_posteriores = [
            (clave, etiquetas[clave], cajones.get(clave, []))
            for clave in PedimentoDocument.RANURAS_POSTERIORES
        ]
        ped.ranuras_del_cliente = [
            (clave, etiquetas[clave], cajones.get(clave, []))
            for clave in PedimentoDocument.RANURAS_DEL_CLIENTE
        ]
        # Las propias que sube el cliente, con su marca de obligatoria. Van en
        # la columna del cliente desde el principio: la empresa las creo para
        # pedirle algo, y el cliente puede subirlo en cuanto lo tenga.
        ped.ranuras_propias_del_cliente = [
            (r.clave, r.etiqueta, cajones.get(r.clave, []), r.obligatoria)
            for r in del_cliente
        ]
        ped.faltan = ped.faltantes_para_revision
        # La tarea en que va, para nombrarla en su encabezado y volver a ella.
        ped.tareas = list(ped.tareas_de_cruce())
        # Se calcula una vez aqui y la plantilla solo la lee: si la pantalla
        # decidiera por su cuenta cuando enseñar cada boton, tarde o temprano
        # enseñaria uno que la vista rechaza.
        ped.editable = ped.se_puede_armar
        ped.listo_para_revision = ped.puede_enviarse_a_revision
        ped.sin_factura = ped.operaciones_sin_factura
        # Lo que deja marcarlo pagado. Se lee de los cajones que ya estan en
        # la mano en vez de preguntarle otra vez a la base.
        ped.tiene_pagado = bool(cajones.get(PedimentoDocument.PEDIMENTO_PAGADO))
        # Las fotos que se pueden elegir: las del expediente de sus propias
        # operaciones, que es donde ya estan.
        if ped.necesita_fotos_de_series:
            # Las operaciones van aparte porque una foto nueva se sube a una
            # de ellas: con un solo bulto no se pregunta, con varios si.
            ped.operaciones_de_fotos = [
                r.operation for r in ped.renglones.select_related('operation')]
            suyas = [op.pk for op in ped.operaciones_de_fotos]
            ped.fotos_candidatas = list(
                OperationDocument.objects.filter(
                    operation_id__in=suyas, file_type='PHOTO')
                .select_related('operation'))
            ped.fotos_elegidas = {d.documento_de_operacion_id
                                  for d in cajones.get(
                                      PedimentoDocument.FOTOS_SERIES, [])}
        else:
            ped.operaciones_de_fotos = []
            ped.fotos_candidatas = []
            ped.fotos_elegidas = set()

    # Y cada embarque, con su factura comercial si la tiene y con los archivos
    # entre los que se puede elegir cual lo es.
    for op in embarques:
        op.docs_del_expediente = list(op.documents.all())
        op.factura_comercial = next(
            (d for d in op.docs_del_expediente
             if d.ranura == OperationDocument.RANURA_FACTURA_COMERCIAL), None)

    contexto.update({
        'pedimentos': lista,
        'embarques': embarques,
        'sin_repartir': sin_repartir,
        'aduana': aduana,
        'nombre_de_aduana': pedimentos.nombre_de_aduana(aduana),
        'patente': patente,
        'resumen': {
            'embarques':      len(embarques),
            'sin_factura':    sum(1 for op in embarques if not op.factura_comercial),
            'sin_repartir':   sum(op.bultos_sueltos for op in sin_repartir),
            'pedimentos':     lista.count(),
            'con_numero':     sum(1 for p in lista if p.tiene_numero),
        },
    })
    return contexto


@login_required
def pedimentos_panel(request):
    """
    Los pedimentos de un cliente, con su reparto y con lo que falta por repartir.

    El cliente se elige arriba. Sin cliente elegido no se pinta ningun reparto:
    juntar los pedimentos de todos los clientes en una sola lista no ayuda a
    nadie, porque un pedimento nunca mezcla dos clientes.
    """
    return render(request, 'warehouse/pedimentos.html',
                  _contexto_de_pedimentos(request))


def _panel_con_error(request, cliente_pk, mensaje, intento=None, solo=None):
    """La pantalla otra vez, con el aviso arriba y sin haber guardado nada."""
    if solo is None:
        solo = request.POST.get('solo')
    return render(request, 'warehouse/pedimentos.html',
                  _contexto_de_pedimentos(request, cliente_pk, str(mensaje),
                                          intento, solo),
                  status=422)


def _error_en_pedimento(request, ped, mensaje, intento=None):
    """El aviso, sobre la tarjeta de `ped` sola: alli es donde se trabajaba."""
    return _panel_con_error(request, ped.customer_id, mensaje, intento,
                            solo=ped.pk)


def _volver_a_la_tarjeta(request, cliente_pk):
    """
    De vuelta a la pantalla tras una accion que no es del pedimento -- la
    factura del embarque --, pero sin perder la tarjeta enfocada de la que salio.
    """
    url = f"{reverse('pedimentos_panel')}?customer={cliente_pk}"
    solo = request.POST.get('solo', '')
    if solo.isdigit():
        url += f'&solo={solo}'
    return redirect(url)


def _pedimento_del_tenant(request, pk):
    """El pedimento `pk` si es de esta empresa; si no, 404."""
    tenant = get_tenant_or_404(request)
    return get_object_or_404(Pedimento, pk=pk, tenant=tenant)


def _volver_al_pedimento(ped):
    """
    La pantalla, con este pedimento solo.

    Armar uno son varias vueltas seguidas --el numero, un archivo, otro
    archivo-- y cada una tiene que caer otra vez en su tarjeta, sin los demas
    pedimentos del cliente alrededor: se entro a este desde su tarea de cruce.
    """
    return redirect(f"{reverse('pedimentos_panel')}?customer={ped.customer_id}"
                    f"&solo={ped.pk}")


def _hermanos_en_curso(ped):
    """
    Los pedimentos del cliente contra los que se comprueba el candado.

    Los pagados no cuentan: ya cruzaron o van en otro camion, asi que su agente
    aduanal no le dice nada al pedimento que se esta armando. Contarlos seria
    rechazar un numero por culpa de uno que en la pantalla ni se ve.
    """
    return (Pedimento.objects
            .filter(tenant=ped.tenant, customer=ped.customer)
            .exclude(pk=ped.pk)
            .exclude(estado=Pedimento.PAGADO))


def _numero_a_las_operaciones(operaciones, antes=''):
    """
    Deja en cada operacion el numero de los pedimentos que la amparan.

    Es lo que hace que el numero tecleado al armar el pedimento aparezca en su
    campo de la pestana Operaciones sin capturarlo dos veces. La operacion solo
    tiene un campo y un embarque puede ir partido en dos pedimentos: con uno
    solo se llenan las tres casillas, y con varios se escriben todos en el
    texto, porque quedarse con uno diria que el otro no existe.

    `antes` es el numero que tenia el pedimento. Si ya nada ampara a la
    operacion, solo se borra el suyo si es ese: lo que otra persona tecleo en
    la entrada y no vino de aqui no es de esta funcion.
    """
    campos = ['pedimento', 'ped_aduana', 'ped_patente', 'ped_consecutivo',
              'updated_at']
    for op in operaciones:
        numeros = []
        for enlace in op.renglones_de_pedimento.select_related('pedimento'):
            numero = enlace.pedimento.numero
            if numero and numero not in numeros:
                numeros.append(numero)

        if len(numeros) == 1:
            casillas, texto = pedimentos.desglosar(numeros[0]), numeros[0]
        elif numeros:
            casillas, texto = ('', '', ''), ', '.join(numeros)[:100]
        elif antes and (op.pedimento or '').strip() == antes:
            casillas, texto = ('', '', ''), ''
        else:
            continue

        if (op.ped_aduana, op.ped_patente, op.ped_consecutivo) == casillas \
                and (op.pedimento or '') == texto:
            continue
        op.ped_aduana, op.ped_patente, op.ped_consecutivo = casillas
        op.pedimento = texto
        op.save(update_fields=campos)


def _operaciones_del_pedimento(ped):
    return [r.operation for r in ped.renglones.select_related('operation')]


def _meter_bultos(ped, op, cuantos, kilos=None):
    """
    Mete bultos de `op` en `ped`. Devuelve el aviso del candado si no se pudo.

    Si la operacion ya tiene un renglon aqui se le suman: dos renglones de la
    misma operacion en el mismo pedimento no significan nada distinto y solo
    harian que las sumas dependieran de como se capturo.

    La entrada puede traer ya su numero de pedimento, tecleado al capturarla.
    Si este pedimento todavia no tiene, se queda con ese: pedir que se vuelva a
    teclear aqui era escribir dos veces el mismo dato, y la segunda con la
    posibilidad de equivocarse. Pasa por el mismo candado que el numero
    tecleado a mano, y si choca no se mete nada. Si la operacion ya va en otro
    pedimento no se adopta: ese numero es del otro, y este tendra el suyo.
    """
    adopta = None
    if not ped.tiene_numero and not op.renglones_de_pedimento.exclude(
            pedimento=ped).exists():
        casillas = (op.ped_aduana, op.ped_patente, op.ped_consecutivo)
        if not pedimentos.numero_corrido(*casillas):
            # Las capturadas antes de las tres casillas solo tienen el texto.
            casillas = pedimentos.desglosar(op.pedimento or '')
        del_embarque = pedimentos.numero_corrido(*casillas)
        if del_embarque:
            choca = pedimentos.choque(
                del_embarque, [h.numero for h in _hermanos_en_curso(ped)])
            if choca:
                return choca['mensaje']
            adopta = casillas

    renglon, creado = PedimentoBundle.objects.get_or_create(
        pedimento=ped, operation=op,
        defaults={'bultos': cuantos, 'weight_kgs': kilos})
    if adopta:
        ped.ped_aduana, ped.ped_patente, ped.ped_consecutivo = adopta
        ped.save(update_fields=['ped_aduana', 'ped_patente', 'ped_consecutivo',
                                'updated_at'])
    if not creado:
        renglon.bultos += cuantos
        if kilos is not None:
            renglon.weight_lbs = None
            renglon.weight_kgs = (renglon.weight_kgs or Decimal('0')) + kilos
        renglon.save()
    # Si acaba de adoptar un numero, tambien les toca a los que ya iban dentro.
    _numero_a_las_operaciones(_operaciones_del_pedimento(ped))
    return None


@login_required
@require_POST
def pedimento_create(request):
    """
    Un pedimento nuevo para un cliente.

    Con `operation` viene de "Armar pedimento" en la tarea de cruce: nace con
    los bultos libres de ese embarque dentro --un pedimento se paga completo
    aunque cruce en dos camiones-- y queda esperando su numero y sus
    documentos. Sin `operation`, nace vacio.
    """
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)
    if profile.is_customer():
        raise Http404

    cliente = get_object_or_404(Catalog, pk=request.POST.get('customer'),
                                tenant=tenant, category='CUSTOMER')

    op = ped = None
    if request.POST.get('operation'):
        op = get_object_or_404(WarehouseOperation, pk=request.POST.get('operation'),
                               tenant=tenant, customer=cliente)
        # Un segundo toque, o un intento que el candado rechazo, no debe dejar
        # un pedimento vacio de mas por cada vez.
        ped = (Pedimento.objects
               .filter(tenant=tenant, customer=cliente,
                       estado=Pedimento.BORRADOR, renglones__isnull=True,
                       ped_consecutivo='')
               .order_by('orden').first())

    if ped is None:
        # El orden se cuenta sobre los que ya existen y no se recalcula nunca
        # mas: un nombre que se mueve al borrar otro pedimento no sirve para
        # hablar por telefono, que es justo para lo que existe "Pedimento 2".
        ultimo = (Pedimento.objects.filter(tenant=tenant, customer=cliente)
                  .aggregate(Max('orden'))['orden__max'] or 0)
        ped = Pedimento.objects.create(tenant=tenant, customer=cliente,
                                       orden=ultimo + 1, created_by=request.user)

    if op is None:
        return redirect(f"{reverse('pedimentos_panel')}?customer={cliente.pk}")

    libres = (op.bundle_qty or 0) - _bultos_repartidos([op]).get(op.pk, 0)
    if libres > 0:
        aviso = _meter_bultos(ped, op, libres)
        if aviso:
            return _error_en_pedimento(request, ped, aviso)
    return _volver_al_pedimento(ped)


@login_required
@require_POST
def pedimento_numero(request, pk):
    """
    Teclear o corregir el numero de un pedimento, con el candado del agente.

    Aqui es donde salta la comprobacion que da sentido a todo el formato: si la
    patente no coincide con la de los pedimentos que ya estan en el grupo, no se
    guarda, y el mensaje dice con cual choca. Un DODA no puede llevar pedimentos
    de dos agentes aduanales, y esperar a descubrirlo al emitir el documento es
    descubrirlo cuando ya no se puede arreglar barato.
    """
    profile = get_profile(request.user)
    if profile.is_customer():
        raise Http404
    ped = _pedimento_del_tenant(request, pk)

    if not ped.se_puede_armar:
        return _error_en_pedimento(request, ped,
            _('%(ped)s is already with the customer; it cannot be changed.')
            % {'ped': ped.etiqueta})

    aduana      = pedimentos.solo_digitos(request.POST.get('ped_aduana'))
    patente     = pedimentos.solo_digitos(request.POST.get('ped_patente'))
    consecutivo = pedimentos.solo_digitos(request.POST.get('ped_consecutivo'))

    intento = {'pk': ped.pk, 'aduana': aduana, 'patente': patente,
               'consecutivo': consecutivo}

    errores = pedimentos.errores_de_casillas(aduana, patente, consecutivo)
    if errores:
        return _error_en_pedimento(request, ped,
                                ' '.join(str(e) for e in errores), intento)

    nuevo = pedimentos.numero_corrido(aduana, patente, consecutivo)
    if nuevo:
        choca = pedimentos.choque(nuevo, [h.numero for h in _hermanos_en_curso(ped)])
        if choca:
            return _error_en_pedimento(request, ped,
                                    choca['mensaje'], intento)

    antes = ped.numero
    ped.ped_aduana, ped.ped_patente, ped.ped_consecutivo = aduana, patente, consecutivo
    ped.save(update_fields=['ped_aduana', 'ped_patente', 'ped_consecutivo',
                            'updated_at'])
    _numero_a_las_operaciones(_operaciones_del_pedimento(ped), antes=antes)
    return _volver_al_pedimento(ped)


@login_required
@require_POST
def pedimento_asignar(request, pk):
    """
    Meter bultos de una operacion en este pedimento.
    """
    profile = get_profile(request.user)
    if profile.is_customer():
        raise Http404
    ped = _pedimento_del_tenant(request, pk)

    if not ped.se_puede_armar:
        return _error_en_pedimento(request, ped,
            _('%(ped)s is already with the customer; it cannot be changed.')
            % {'ped': ped.etiqueta})

    op = get_object_or_404(WarehouseOperation, pk=request.POST.get('operation'),
                           tenant=ped.tenant, customer=ped.customer)

    try:
        cuantos = int(request.POST.get('bultos') or 0)
    except (TypeError, ValueError):
        cuantos = 0

    # No se puede meter mas de lo que llego. El caso de "19 de 20" es normal y
    # se apoya; el de "21 de 20" es un error de dedo, y dejarlo pasar solo
    # aplaza el problema hasta que alguien cuente los bultos en el anden.
    dentro = _bultos_repartidos([op]).get(op.pk, 0)
    libres = (op.bundle_qty or 0) - dentro
    if cuantos < 1 or cuantos > libres:
        return _error_en_pedimento(request, ped,
            _('%(op)s has %(libres)d bundles left to assign.')
            % {'op': op.custom_id, 'libres': libres})

    # El peso de estos bultos se teclea, en kilos, que es con lo que se trabaja
    # de este lado. Es opcional: si el renglon lleva la entrada completa, los
    # kilos salen del registro de la entrada (`PedimentoBundle.kilos`); solo
    # cuando la entrada se parte hace falta decir cuanto pesa esta parte.
    try:
        kilos = Decimal(request.POST.get('weight_kgs') or '')
    except (InvalidOperation, TypeError):
        kilos = None

    aviso = _meter_bultos(ped, op, cuantos, kilos)
    if aviso:
        return _error_en_pedimento(request, ped, aviso)
    return _volver_al_pedimento(ped)


@login_required
@require_POST
def pedimento_quitar(request, pk):
    """Sacar un renglon del reparto: los bultos vuelven a estar sin asignar."""
    profile = get_profile(request.user)
    if profile.is_customer():
        raise Http404
    ped = _pedimento_del_tenant(request, pk)
    if not ped.se_puede_armar:
        return _error_en_pedimento(request, ped,
            _('%(ped)s is already with the customer; it cannot be changed.')
            % {'ped': ped.etiqueta})

    renglon = get_object_or_404(PedimentoBundle, pk=request.POST.get('renglon'),
                                pedimento=ped)
    op = renglon.operation
    renglon.delete()
    # El embarque ya no va en este pedimento: su numero no puede seguir en la
    # pestana Operaciones, ni adoptarse al meterlo en otro.
    _numero_a_las_operaciones([op], antes=ped.numero)
    return _volver_al_pedimento(ped)


@login_required
@require_POST
def pedimento_borrar(request, pk):
    """
    Borrar un pedimento entero.

    Solo mientras esta en borrador: uno que ya salio a revision es algo que el
    cliente tiene delante, y hacerlo desaparecer de su pantalla sin mas no es
    una correccion, es dejarle mirando un hueco.
    """
    profile = get_profile(request.user)
    if profile.is_customer():
        raise Http404
    ped = _pedimento_del_tenant(request, pk)
    cliente_id = ped.customer_id
    if ped.estado != Pedimento.BORRADOR:
        return _error_en_pedimento(
            request, ped,
            _('This pedimento already went to the customer; it cannot be deleted.'))
    operaciones, antes = _operaciones_del_pedimento(ped), ped.numero
    ped.delete()
    _numero_a_las_operaciones(operaciones, antes=antes)
    # Si se estaba viendo solo, ya no queda nada que ver aqui: a la tarea.
    if request.POST.get('solo'):
        return redirect(f"{reverse('cruces_panel')}?customer={cliente_id}")
    return redirect(f"{reverse('pedimentos_panel')}?customer={cliente_id}")


# ── Las ranuras del pedimento ────────────────────────────────────────────────
#
# Lo que el cliente revisa son seis ranuras, y el boton de enviar a revision se
# enciende solo cuando estan las que hacen falta. La lista de lo que falta la
# calcula el propio pedimento; aqui solo se llena y se vacia.


def _guess_type(nombre):
    """De que tipo es un archivo, por su extension."""
    ext = nombre.rsplit('.', 1)[-1].lower() if '.' in nombre else ''
    if ext in ('jpg', 'jpeg', 'png', 'gif', 'webp', 'heic'):
        return 'PHOTO'
    if ext in ('mp4', 'mov', 'avi', 'mkv', 'webm'):
        return 'VIDEO'
    if ext in ('pdf', 'doc', 'docx', 'xls', 'xlsx', 'csv'):
        return 'DOCUMENT'
    return 'OTHER'


@login_required
@require_POST
def pedimento_subir(request, pk):
    """
    Meter un archivo en una ranura del pedimento.

    Las ranuras de recepcion -- la manifestacion de valor y su acuse -- las
    llena el cliente, asi que a el si se le deja subir. Las de envio son del
    lado de la casa.
    """
    profile = get_profile(request.user)
    ped = _pedimento_del_tenant(request, pk)

    ranura = request.POST.get('ranura', '')
    activas = RanuraDePedimento.objects.filter(
        tenant=ped.tenant, propia=True, activa=True)
    # Las propias se reparten: las de la empresa van con el envio a revision y
    # se cierran con el; las del cliente las llena el, como la manifestacion.
    propias_de_empresa = {r.clave for r in activas if not r.de_cliente}
    propias_del_cliente = {r.clave for r in activas if r.de_cliente}
    if ranura not in dict(PedimentoDocument.RANURAS) \
            and ranura not in propias_de_empresa | propias_del_cliente:
        raise Http404

    if profile.is_customer():
        # El cliente solo llena lo suyo, y solo en sus pedimentos.
        if ranura not in PedimentoDocument.RANURAS_DEL_CLIENTE \
                and ranura not in propias_del_cliente:
            raise Http404
        if ped.customer_id != getattr(profile.customer, 'pk', None):
            raise Http404

    if (ranura in PedimentoDocument.RANURAS_DE_ENVIO or ranura in propias_de_empresa) \
            and not ped.se_puede_armar:
        return _error_en_pedimento(request, ped,
            _('%(ped)s is already with the customer; its documents cannot be '
              'changed.') % {'ped': ped.etiqueta})

    archivos = request.FILES.getlist('archivo')
    if not archivos:
        return _error_en_pedimento(request, ped,
                                _('Pick a file first.'))
    for f in archivos:
        PedimentoDocument.objects.create(
            pedimento=ped, ranura=ranura, file=f, original_name=f.name,
            uploaded_by=request.user)
    return _volver_al_pedimento(ped)


@login_required
@require_POST
def pedimento_quitar_documento(request, pk):
    """Vaciar un renglon de una ranura."""
    profile = get_profile(request.user)
    if profile.is_customer():
        raise Http404
    ped = _pedimento_del_tenant(request, pk)
    if not ped.se_puede_armar:
        return _error_en_pedimento(request, ped,
            _('%(ped)s is already with the customer; it cannot be changed.')
            % {'ped': ped.etiqueta})

    doc = get_object_or_404(PedimentoDocument, pk=request.POST.get('documento'),
                            pedimento=ped)
    doc.delete()
    return _volver_al_pedimento(ped)


@login_required
@require_POST
def pedimento_fotos_de_series(request, pk):
    """
    Elegir del expediente las fotos de numeros de serie.

    No se suben otra vez: ya se tomaron al recibir la mercancia y viven en el
    expediente de la operacion. Subirlas de nuevo crearia dos verdades sobre la
    misma caja, y el dia que no cuadren nadie sabria cual mirar.
    """
    profile = get_profile(request.user)
    if profile.is_customer():
        raise Http404
    ped = _pedimento_del_tenant(request, pk)

    if not ped.se_puede_armar:
        return _error_en_pedimento(request, ped,
            _('%(ped)s is already with the customer; it cannot be changed.')
            % {'ped': ped.etiqueta})

    # Solo se pueden elegir documentos de las operaciones que van dentro.
    operaciones = [r.operation_id for r in ped.renglones.all()]
    elegidos = list(OperationDocument.objects.filter(
        pk__in=request.POST.getlist('documento'), operation_id__in=operaciones))

    # Si la foto de la serie todavia no esta en el expediente -- se recibio
    # sin ella, o la que hay es de otra cosa --, se sube desde aqui mismo. Va
    # al expediente de la operacion y no al pedimento, para que siga habiendo
    # una sola verdad sobre la caja, y queda elegida de una vez.
    archivos = request.FILES.getlist('archivo')
    if archivos:
        op = (WarehouseOperation.objects
              .filter(pk__in=operaciones, pk=request.POST.get('operacion'))
              .first())
        if op is None:
            if len(operaciones) != 1:
                return _error_en_pedimento(request, ped,
                    _('Choose which shipment the photos belong to.'))
            op = WarehouseOperation.objects.get(pk=operaciones[0])
        elegidos += guardar_en_expediente(op, archivos, request.user)

    ped.documentos.filter(ranura=PedimentoDocument.FOTOS_SERIES).delete()
    for doc in elegidos:
        PedimentoDocument.objects.create(
            pedimento=ped, ranura=PedimentoDocument.FOTOS_SERIES,
            documento_de_operacion=doc, uploaded_by=request.user)
    return _volver_al_pedimento(ped)


@login_required
@require_POST
def operacion_marcar_factura(request, pk):
    """
    Decir cual de los archivos del expediente es la factura comercial.

    Es una de las dos condiciones para mandar a revision, y hasta ahora el
    sistema no podia contestarla: el expediente tenia fotos, guias y facturas
    todas del mismo color. Marcarla no mueve el archivo ni lo duplica; solo
    dice que papel hace.
    """
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)

    op = get_object_or_404(WarehouseOperation, pk=pk, tenant=tenant)
    if profile.is_customer() and not customer_can_access_op(request.user, op):
        raise Http404

    doc_id = request.POST.get('documento')
    volver = request.POST.get('customer') or (op.customer_id or '')
    desde_la_hoja = request.POST.get('desde') == 'impuestos'

    # Una operacion tiene una factura comercial, no varias: marcar otra
    # sustituye a la anterior en vez de dejar dos candidatas.
    op.documents.filter(
        ranura=OperationDocument.RANURA_FACTURA_COMERCIAL
    ).update(ranura='')
    if doc_id:
        doc = get_object_or_404(OperationDocument, pk=doc_id, operation=op)
        doc.ranura = OperationDocument.RANURA_FACTURA_COMERCIAL
        doc.save(update_fields=['ranura'])

    if desde_la_hoja or profile.is_customer():
        if doc_id:
            request.session['aviso_de_impuestos'] = str(
                _('Invoice of %(id)s marked.') % {'id': op.custom_id})
        return redirect(f"{reverse('impuestos_panel')}?customer={volver}")
    return _volver_a_la_tarjeta(request, volver)


@login_required
@require_POST
def operacion_subir_factura(request, pk):
    """
    Subir la factura comercial de un embarque.

    La sube tambien el cliente, y es lo normal: la factura es suya, se la manda
    su proveedor, y el sitio donde lee que falta -- el NO de su hoja -- tiene
    que ser el sitio donde la sube. Lo unico que se le acota es a cuales: solo
    los embarques que ya puede ver.

    Se vuelve a la pantalla desde la que se subio. Antes se terminaba siempre
    en la de pedimentos, que un cliente ni siquiera abre.
    """
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)

    op = get_object_or_404(WarehouseOperation, pk=pk, tenant=tenant)
    if profile.is_customer() and not customer_can_access_op(request.user, op):
        raise Http404

    volver = request.POST.get('customer') or (op.customer_id or '')
    # De donde vino. La hoja de impuestos lo dice; la de pedimentos no manda
    # nada y se queda con su comportamiento de siempre.
    desde_la_hoja = request.POST.get('desde') == 'impuestos'
    a_la_hoja = f"{reverse('impuestos_panel')}?customer={volver}"

    archivo = request.FILES.get('archivo')
    if not archivo:
        if desde_la_hoja or profile.is_customer():
            request.session['error_de_impuestos'] = str(_('Pick a file first.'))
            return redirect(a_la_hoja)
        return _panel_con_error(request, volver, _('Pick a file first.'))

    op.documents.filter(
        ranura=OperationDocument.RANURA_FACTURA_COMERCIAL
    ).update(ranura='')
    OperationDocument.objects.create(
        tenant=tenant, operation=op, file=archivo,
        file_type=_guess_type(archivo.name), original_name=archivo.name,
        uploaded_by=request.user,
        ranura=OperationDocument.RANURA_FACTURA_COMERCIAL)

    if desde_la_hoja or profile.is_customer():
        request.session['aviso_de_impuestos'] = str(
            _('Invoice of %(id)s uploaded.') % {'id': op.custom_id})
        return redirect(a_la_hoja)
    return _volver_a_la_tarjeta(request, volver)


@login_required
@require_POST
def pedimento_enviar_a_revision(request, pk):
    """
    Mandarlo al cliente.

    El boton solo se pinta encendido cuando se puede, pero la comprobacion se
    repite aqui: un boton deshabilitado es una cortesia de la pantalla, no un
    candado, y este pedimento va a salir a la vista del cliente.
    """
    profile = get_profile(request.user)
    if profile.is_customer():
        raise Http404
    ped = _pedimento_del_tenant(request, pk)

    if not ped.enviar_a_revision():
        faltan = ped.faltantes_para_revision
        return _error_en_pedimento(request, ped,
            _('It cannot go to review yet — missing: %(faltan)s.')
            % {'faltan': ', '.join(str(f) for f in faltan)} if faltan else
            _('This pedimento is not in a state that can be sent to review.'))
    # El cliente se entera por correo: mientras no lo aprueba no se valida ni
    # se paga, y sin el aviso tendria que acordarse de entrar a mirar. Sale
    # fuera de la peticion, como el del chat; el resultado queda en la
    # bitacora de avisos.
    notifications.en_segundo_plano(
        notifications.avisar_pedimento_en_revision, ped,
        triggered_by=request.user)
    return _volver_al_pedimento(ped)


def _pedimento_del_cliente(request, pk):
    """
    El pedimento `pk` si quien pide es el cliente dueño; si no, 404.

    Contestar la revision es del cliente y solo del cliente: la aprobacion es
    su firma para que se pague con su dinero. Si la casa pudiera pulsarla, el
    boton dejaria de significar eso.
    """
    profile = get_profile(request.user)
    if not profile.is_customer():
        raise Http404
    ped = _pedimento_del_tenant(request, pk)
    if ped.customer_id != getattr(profile.customer, 'pk', None):
        raise Http404
    return ped


@login_required
@require_POST
def pedimento_aprobar(request, pk):
    """
    El OK del cliente: que se valide y se pague, y el dia en que se paga.

    La fecha de pago es obligatoria y no puede ser de antes de hoy: es cuando
    el cliente tendra el dinero de los impuestos, y la casa la lee en la tarea
    de cruce para saber cuando pagar.
    """
    ped = _pedimento_del_cliente(request, pk)
    if ped.estado != Pedimento.EN_REVISION:
        return _error_en_pedimento(request, ped,
            _('%(ped)s is not waiting for your review.') % {'ped': ped.etiqueta})
    try:
        fecha_de_pago = date.fromisoformat((request.POST.get('fecha_de_pago') or '').strip())
    except ValueError:
        return _error_en_pedimento(request, ped,
            _('Tell us the payment date to approve %(ped)s.') % {'ped': ped.etiqueta})
    if fecha_de_pago < timezone.localdate():
        return _error_en_pedimento(request, ped,
            _('The payment date cannot be before today.'))
    if not ped.aprobar(request.user, fecha_de_pago):
        return _error_en_pedimento(request, ped,
            _('%(ped)s is not waiting for your review.') % {'ped': ped.etiqueta})
    # La casa se entera por correo: es su señal para validar y pagar.
    notifications.en_segundo_plano(
        notifications.avisar_pedimento_aprobado, ped,
        triggered_by=request.user)
    return _volver_al_pedimento(ped)


@login_required
@require_POST
def pedimento_pedir_correcciones(request, pk):
    """El cliente lo devuelve, diciendo que hay que cambiar."""
    ped = _pedimento_del_cliente(request, pk)
    if ped.estado != Pedimento.EN_REVISION:
        return _error_en_pedimento(request, ped,
            _('%(ped)s is not waiting for your review.') % {'ped': ped.etiqueta})
    if not ped.pedir_correcciones(request.user, request.POST.get('correcciones')):
        return _error_en_pedimento(request, ped,
            _('Write what has to be corrected in %(ped)s.') % {'ped': ped.etiqueta})
    # La casa se entera por correo, con lo que hay que corregir dentro.
    notifications.en_segundo_plano(
        notifications.avisar_correcciones_pedidas, ped,
        triggered_by=request.user)
    return _volver_al_pedimento(ped)


@login_required
@require_POST
def pedimento_marcar_validado(request, pk):
    """La casa apunta que el agente aduanal ya lo valido."""
    if get_profile(request.user).is_customer():
        raise Http404
    ped = _pedimento_del_tenant(request, pk)
    if not ped.marcar_validado():
        if ped.estado == Pedimento.APROBADO:
            mensaje = _('%(ped)s cannot be validated yet: the customer has to '
                        'upload %(lista)s.') % {
                'ped': ped.etiqueta,
                'lista': ', '.join(str(f) for f in ped.faltan_del_cliente)}
        else:
            mensaje = _('%(ped)s can only be validated after the customer '
                        'approves it.') % {'ped': ped.etiqueta}
        return _error_en_pedimento(request, ped, mensaje)
    return _volver_al_pedimento(ped)


@login_required
@require_POST
def pedimento_marcar_pagado(request, pk):
    """La casa apunta que ya se pago, con el pedimento pagado en su ranura."""
    if get_profile(request.user).is_customer():
        raise Http404
    ped = _pedimento_del_tenant(request, pk)
    if not ped.marcar_pagado():
        if ped.estado != Pedimento.VALIDADO:
            mensaje = _('%(ped)s has to be validated before it is paid.')
        else:
            mensaje = _('Upload the paid pedimento to %(ped)s first.')
        return _error_en_pedimento(request, ped,
                                mensaje % {'ped': ped.etiqueta})
    return _volver_al_pedimento(ped)


@login_required
@require_POST
def pedimento_quitar_pagado(request, pk):
    """La casa se equivoco al marcarlo pagado: vuelve a validado."""
    if get_profile(request.user).is_customer():
        raise Http404
    ped = _pedimento_del_tenant(request, pk)
    if not ped.quitar_pagado(request.user):
        salieron = list(ped.tareas_que_ya_salieron())
        if salieron:
            mensaje = _('%(ped)s cannot stop being paid: the load order of '
                        '%(tareas)s was already issued with it.') % {
                'ped': ped.etiqueta,
                'tareas': ', '.join(str(t) for t in salieron)}
        else:
            mensaje = _('%(ped)s is not marked as paid.') % {'ped': ped.etiqueta}
        return _error_en_pedimento(request, ped, mensaje)
    return _volver_al_pedimento(ped)


@login_required
@require_POST
def pedimento_quitar_validado(request, pk):
    """La casa se equivoco al marcarlo validado: vuelve a aprobado."""
    if get_profile(request.user).is_customer():
        raise Http404
    ped = _pedimento_del_tenant(request, pk)
    if not ped.quitar_validado(request.user):
        return _error_en_pedimento(request, ped,
            _('%(ped)s is not validated; if it is paid, remove the paid mark first.')
            % {'ped': ped.etiqueta})
    return _volver_al_pedimento(ped)


@login_required
@require_POST
def pedimento_reabrir(request, pk):
    """
    Aprobado a borrador, para rehacerlo con documentos nuevos.

    El caso es la tarea que se cancelo antes de validar y pagar: para ir en
    otro cruce, el pedimento necesita papeles con fechas actualizadas y una
    revision nueva del cliente.
    """
    if get_profile(request.user).is_customer():
        raise Http404
    ped = _pedimento_del_tenant(request, pk)
    if not ped.reabrir(request.user):
        salieron = list(ped.tareas_que_ya_salieron())
        if salieron:
            mensaje = _('%(ped)s cannot be reopened: the load order of '
                        '%(tareas)s was already issued with it.') % {
                'ped': ped.etiqueta,
                'tareas': ', '.join(str(t) for t in salieron)}
        else:
            mensaje = _('Only an approved pedimento can be reopened; if it is '
                        'validated or paid, remove those marks first.')
        return _error_en_pedimento(request, ped, mensaje)
    return _volver_al_pedimento(ped)


@login_required
def pedimento_archivo(request, pk):
    """
    Entrega un archivo de una ranura del pedimento.

    Misma puerta que `document_file` y por la misma razon: el bucket esta
    publicado, asi que enlazar a el directamente seria entregar el archivo a
    cualquiera que acierte la ruta, sin sesion y sin dejar rastro. Aqui hay que
    estar dentro, hay que ser de la empresa -- o el cliente dueño del pedimento
    -- y el enlace que sale caduca en minutos.

    Un renglon que apunta al expediente de una operacion se delega en
    `document_file`, que ya sabe comprobar el acceso a esa operacion. Asi la
    regla vive en un solo sitio.
    """
    tenant = get_tenant_or_404(request)
    doc = get_object_or_404(
        PedimentoDocument.objects.select_related('pedimento',
                                                 'documento_de_operacion'),
        pk=pk, pedimento__tenant=tenant)

    profile = get_profile(request.user)
    if profile.is_customer() and \
       doc.pedimento.customer_id != getattr(profile.customer, 'pk', None):
        return HttpResponse(_('Permission denied.'), status=403)

    if doc.documento_de_operacion_id:
        return document_file(request, doc.documento_de_operacion_id)

    if not doc.file or not doc.file.name:
        raise Http404('El documento no tiene archivo')

    descargar = request.GET.get('download') == '1'
    # El nombre armado con los datos del embarque y el tipo, al bajarlo y al
    # verlo: guardado desde el navegador sale igual.
    nombre = doc.nombre_de_descarga()

    logger.info('Documento de pedimento %s (%s) abierto por %s en %s%s',
                doc.pk, doc.file.name, request.user.username, tenant.subdomain,
                ' [descarga]' if descargar else '')

    firmada = url_firmada(doc.file, descargar_como=nombre if descargar else None,
                          ver_como=None if descargar else nombre)
    if firmada:
        respuesta = redirect(firmada)
        respuesta['Cache-Control'] = 'private, no-store'
        return respuesta
    try:
        contenido = doc.file.open('rb')
    except Exception as e:
        logger.warning('No se pudo abrir el archivo del pedimento %s: %s', doc.pk, e)
        raise Http404('El archivo no esta disponible')
    return FileResponse(contenido, as_attachment=descargar, filename=nombre)


@login_required
@require_GET
def pedimento_zip(request, pk):
    """
    Todo el expediente del pedimento en un ZIP.

    Es lo que se le manda al agente aduanal y lo que el cliente se lleva de una
    vez. Los archivos van con el nombre de su ranura delante, porque un ZIP con
    cinco PDF llamados como salieron del escaner no se puede repartir: quien lo
    abre tiene que poder decir cual es el COVE sin abrirlos todos.

    La factura comercial **no** va dentro. Es del cliente y ya la tiene: se la
    mando el a la casa, y devolversela es hacerle buscar entre sus propios
    archivos el que le importa.
    """
    tenant = get_tenant_or_404(request)
    ped = get_object_or_404(Pedimento, pk=pk, tenant=tenant)

    profile = get_profile(request.user)
    if profile.is_customer() and \
       ped.customer_id != getattr(profile.customer, 'pk', None):
        return HttpResponse(_('Permission denied.'), status=403)

    base = ped.base_de_descarga

    buf = BytesIO()
    metidos = 0
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        # Se numera dentro de cada ranura para que dos fotos de series no se
        # pisen al llamarse igual.
        por_ranura = {}
        for doc in ped.documentos.select_related('documento_de_operacion'):
            por_ranura.setdefault(doc.ranura, []).append(doc)

        for ranura, docs in por_ranura.items():
            ancho = _ancho_de_numeracion(len(docs))
            for idx, doc in enumerate(docs, 1):
                archivo = doc.archivo
                if not archivo or not archivo.name:
                    continue
                sufijo = f' {idx:0{ancho}d}' if len(docs) > 1 else ''
                # Guion normal y no raya: el nombre viaja dentro de un ZIP
                # que se abre en la maquina de quien lo recibe, y los
                # descompresores viejos de Windows todavia leen los nombres en
                # cp437. Un caracter que no este ahi sale como basura.
                destino = doc.nombre_de_descarga(base=base, sufijo=sufijo)
                try:
                    archivo.open('rb')
                    try:
                        zf.writestr(destino, archivo.read())
                        metidos += 1
                    finally:
                        archivo.close()
                except Exception as e:
                    logger.warning('No se pudo agregar al ZIP el documento de '
                                   'pedimento %s: %s', doc.pk, e)

    if not metidos:
        raise Http404('El pedimento no tiene archivos')

    buf.seek(0)
    resp = HttpResponse(buf.read(), content_type='application/zip')
    resp['Content-Disposition'] = f'attachment; filename="{base}.zip"'
    return resp


# ═══════════════════════════════════════════════════════════════════════════
#  LA HOJA DE IMPUESTOS
# ═══════════════════════════════════════════════════════════════════════════
#
# Una por cliente, viva desde que le llega el primer embarque hasta que cruza
# el ultimo. No se abre "al llegar a un paso": esta siempre, y se mira tres
# veces al dia -- despues de capturar una entrada, cuando llega una factura, y
# cuando el cliente llama preguntando cuanto va a pagar.
#
# De toda la tabla, la unica columna que se teclea es la del valor.


def enlazar_renglon_de_impuestos(op, usuario=None, valor=None,
                                 expresion='', tiene_factura=None):
    """
    El renglon de la hoja que le toca a esta operacion.

    Solo para las entradas y solo con cliente: una salida no se reporta al
    cliente como impuesto por pagar, y un renglon sin cliente no cabe en
    ninguna hoja porque la hoja es por cliente.

    Si ya hay un renglon suelto -- creado cuando la factura llego antes que la
    mercancia -- con el mismo pedido, se enlaza en vez de crear otro. Partir en
    dos la historia del mismo embarque es peor que no tenerla.
    """
    if op.operation_type != 'ENTRY' or not op.customer_id or not op.tenant_id:
        return None
    if RenglonDeImpuestos.objects.filter(operation=op).exists():
        return None

    pedido = (op.po_order or '').strip()
    suelto = None
    if pedido:
        suelto = RenglonDeImpuestos.objects.filter(
            tenant=op.tenant, customer=op.customer, operation__isnull=True,
            po_order__iexact=pedido).first()
    if suelto:
        suelto.operation = op
        suelto.updated_by = usuario
        campos = ['operation', 'updated_by', 'updated_at']
        # El valor tecleado al capturar manda sobre el que trajera el renglon
        # suelto: el de la entrada se escribio con el papel del embarque
        # delante, y el suelto era una previsión.
        if valor is not None:
            anterior = suelto.propuesta()
            suelto.valor_expresion = expresion or str(valor)
            suelto.valor_mercancia = valor
            suelto.seguir_la_propuesta(anterior)
            campos += ['valor_expresion', 'valor_mercancia', 'impuesto_reportado']
        if tiene_factura is not None:
            suelto.factura_manual = tiene_factura
            campos.append('factura_manual')
        suelto.save(update_fields=campos)
        return suelto
    renglon = RenglonDeImpuestos.objects.create(
        tenant=op.tenant, customer=op.customer, operation=op,
        po_order=pedido, updated_by=usuario,
        valor_expresion=(expresion or '') if valor is not None else '',
        valor_mercancia=valor,
        factura_manual=tiene_factura)
    # Nace con valor: la hoja del cliente arranca ya con la cifra propuesta
    # (la exacta mas el margen, a numero cerrado) en vez de la exacta.
    if valor:
        renglon.seguir_la_propuesta(None)
        renglon.save(update_fields=['impuesto_reportado', 'updated_at'])
    return renglon


@login_required
def impuestos_panel(request):
    """
    La hoja del cliente: sus embarques y lo que va a pagar por ellos.

    Es la hoja que se lleva meses mandando por correo, columna por columna y en
    su orden, y no se reorganiza: el cliente lleva meses leyendola asi. Lo que
    cambia no es la forma, es de donde salen los datos -- el status, las
    fechas, la entrada, el pedido y el pedimento ya estan en el sistema por
    haber hecho el trabajo.

    Aqui **no** viven los calculos. El valor de mercancia, los fletes, los
    incrementables, la tasa de IGI, el DTA, el IVA y el colchon del tipo de
    cambio son cosa del tenant y del agente aduanal, y tienen su pantalla
    aparte. En esta sale el impuesto aproximado y nada mas, que es la cifra por
    la que el cliente llama.
    """
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)

    clientes = Catalog.objects.filter(
        tenant=tenant, category='CUSTOMER', active=True).order_by('name')
    if profile.is_customer():
        clientes = clientes.filter(pk=getattr(profile.customer, 'pk', None))
        cliente = clientes.first()
    else:
        pedido = request.GET.get('customer')
        cliente = clientes.filter(pk=pedido).first() if pedido else None

    # Quien puede abrir la pantalla de los calculos. El cliente arma su hoja
    # -- agrega embarques, quita renglones, sube facturas y mueve el tipo de
    # cambio para ver que pasaria -- pero no ve de que se compone la cifra.
    ve_los_calculos = not profile.is_customer()

    # Quien puede tocar la hoja: agregar una linea a mano, quitar renglones y
    # mandarla por correo. El cliente lee la suya y sube facturas; el resto lo
    # hace la casa.
    puede_escribir = not profile.is_customer()

    # El renglon cuyo calculo se estaba mirando antes de guardar. Se reabre solo
    # al cargar la hoja: sin esto, cada guardado costaria volver a buscar la
    # fila en una hoja de cuarenta embarques.
    abierto = request.GET.get('abierto', '')
    # El renglon recien guardado: la hoja baja a el y destella su estimado.
    guardado = request.GET.get('guardado', '')

    contexto = {
        'clientes': clientes,
        'cliente': cliente,
        'profile': profile,
        've_los_calculos': ve_los_calculos,
        'puede_escribir': puede_escribir,
        'abierto': abierto if (abierto.isdigit() and ve_los_calculos) else '',
        'guardado': guardado if guardado.isdigit() else '',
        'ahora': timezone.localtime(),
        'error': request.session.pop('error_de_impuestos', None),
        'aviso': request.session.pop('aviso_de_impuestos', None),
    }
    if cliente is None:
        return render(request, 'warehouse/impuestos.html', contexto)

    parametros = ParametrosDeImpuestos.vigentes(tenant)
    # El pedimento y la factura de cada embarque se traen de una vez: antes
    # cada renglon los preguntaba por su lado, varias veces, y la hoja de un
    # cliente con 300 embarques hacia mas de 600 consultas.
    renglones = list(RenglonDeImpuestos.objects
                     .filter(tenant=tenant, customer=cliente, en_la_hoja=True)
                     .select_related('operation', 'carrier', 'customer', 'tenant')
                     .prefetch_related(
                         Prefetch('operation__renglones_de_pedimento',
                                  queryset=PedimentoBundle.objects
                                  .select_related('pedimento')
                                  .order_by('operation__custom_id', 'pk')),
                         Prefetch('operation__documents',
                                  queryset=OperationDocument.objects.filter(
                                      ranura=OperationDocument.RANURA_FACTURA_COMERCIAL),
                                  to_attr='_facturas_comerciales'),
                         # Los archivos del embarque, para elegir cual es la factura.
                         'operation__documents')
                     .order_by('-created_at'))
    renglones = _cerrar_los_que_ya_terminaron(renglones)
    # Los parametros de cada fecha, elegidos en memoria: una consulta para
    # toda la hoja en vez de una por renglon.
    elegir = ParametrosDeImpuestos.selector(tenant)

    total = Decimal('0')
    sin_factura = 0
    esperando = 0
    for r in renglones:
        # Los archivos que ya tiene el embarque, para poder decir cual de ellos
        # es la factura sin volver a subirla. Solo se piden cuando falta: si la
        # factura ya esta, no hay nada que elegir.
        r.del_expediente = ([] if r.tiene_factura or not r.operation_id
                            else list(r.operation.documents.all()))
        r.estimado = r.estimar(elegir)
        if r.estimado:
            total += r.estimado
        if not r.tiene_factura:
            sin_factura += 1
        if r.la_pelota_es_del_cliente:
            esperando += 1

    # El orden de la hoja no es el de llegada: es el de la prisa. Primero lo
    # que falta, despues lo demas. La misma hoja, ordenada por lo que va a
    # doler antes.
    orden = {RenglonDeImpuestos.NO_HA_LLEGADO: 3, RenglonDeImpuestos.ETA: 3,
             RenglonDeImpuestos.ELAB_PED: 0, RenglonDeImpuestos.EN_REVISION: 1,
             RenglonDeImpuestos.LISTO_PAGO: 2, RenglonDeImpuestos.PAGADO: 4}
    renglones.sort(key=lambda r: (0 if not r.tiene_factura else 1,
                                  orden.get(r.status, 5)))

    # Lo que se le manda al navegador para contestar "y si el tipo de cambio
    # fuera otro": dos numeros por renglon y ninguna cifra del desglose.
    #
    # El total de un renglon es lineal en el tipo de cambio, asi que se puede
    # partir en `coeficiente * tc + fijo`. El valor de mercancia, los fletes,
    # los incrementables y la tasa de IGI se quedan en el servidor: son del
    # tenant y del agente aduanal, y antes viajaban enteros en el codigo fuente
    # de una pantalla que se cuida de no enseñarlos. El tipo de cambio de
    # trabajo tampoco se manda, por lo mismo.
    #
    # `fijo` lleva la prevalidacion -- que no depende del tipo de cambio -- y el
    # salto del redondeo de la casa, que se conserva al simular: si el estimado
    # que se mando llevaba quinientos pesos de mas, con otro tipo de cambio los
    # sigue llevando. El redondeo es una decision, no un efecto del cambio.
    #
    # Lo ya pagado no entra: su impuesto dejo de ser un estimado el dia que se
    # pago, y moverlo con el tipo de cambio de una simulacion seria decirle al
    # cliente que puede ahorrar en algo que ya salio de su cuenta. Se suma
    # aparte, para que el total simulado siga siendo el total de la hoja.
    para_simular = []
    total_fijo = Decimal('0')
    for r in renglones:
        if r.status == RenglonDeImpuestos.PAGADO or not r.valor_mercancia:
            if r.estimado:
                total_fijo += r.estimado
            continue
        cuenta = r.calcular(parametros)
        salto = ((r.impuesto_reportado - cuenta['T_total_pedimento'])
                 if r.impuesto_reportado is not None else Decimal('0'))
        suma_usd = ((r.valor_mercancia or 0) + (r.fletes or 0)
                    + (r.incrementables or 0))
        tasa = cuenta['tasa_dta_aplicada'] + (r.tasa_igi or 0)
        coeficiente = suma_usd * (tasa * (1 + impuestos.TASA_DE_IVA)
                                  + impuestos.TASA_DE_IVA)
        para_simular.append({
            'coef': str(coeficiente),
            'fijo': str(parametros.prevalidacion + salto),
        })

    # Los que el boton de mandar a cruce lleva ya marcados: los que la hoja dice
    # listos -- el cliente aprobo el pedimento, o ya se pago -- y que todavia
    # pueden cruzar. Se cruzan con lo libre para no llegar a la otra pantalla
    # con avisos de "ya va en otro cruce" por cada uno que ya salio.
    libres = {op.pk for op in _libres_del_cliente(tenant, cliente)}
    listos_para_cruzar = [
        r.operation_id for r in renglones
        if r.operation_id in libres
        and r.status in (RenglonDeImpuestos.LISTO_PAGO, RenglonDeImpuestos.PAGADO)]

    contexto.update({
        'renglones': renglones,
        'listos_para_cruzar': ','.join(str(pk) for pk in listos_para_cruzar),
        'parametros': parametros,
        'total': total,
        'para_simular': para_simular,
        'total_fijo': total_fijo,
        'quitados': RenglonDeImpuestos.objects.filter(
            tenant=tenant, customer=cliente, en_la_hoja=False).count(),
        'resumen': {
            'abiertos':    len(renglones),
            'sin_factura': sin_factura,
            'esperando':   esperando,
        },
    })
    return render(request, 'warehouse/impuestos.html', contexto)


@login_required
@require_POST
def operaciones_a_impuestos(request):
    """
    Los embarques marcados en Operaciones, a la hoja de impuestos.

    Una entrada capturada entra sola a la hoja, asi que esto no es la puerta
    normal: es para las dos veces que hace falta a mano -- un embarque que se
    quito de la hoja y hay que devolver, y los que son anteriores a que el
    calculo existiera.

    Solo entradas: una salida o un trasbordo no pagan pedimento, y meterlos en
    la hoja seria enseñarle al cliente renglones que nunca van a tener cifra.
    """
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)
    if profile.is_customer():
        return HttpResponse(msg_error(_('Permission denied.')), status=422)

    pks = [p for p in request.POST.getlist('op_sel') if p.isdigit()]
    if not pks:
        return HttpResponse(msg_error(_('No shipments selected.')))

    operaciones = (WarehouseOperation.objects
                   .filter(pk__in=pks, tenant=tenant)
                   .select_related('customer'))

    puestos, devueltos, sin_cliente, no_entradas = 0, 0, 0, 0
    for op in operaciones:
        if op.operation_type != 'ENTRY':
            no_entradas += 1
            continue
        if not op.customer_id:
            sin_cliente += 1
            continue
        renglon = RenglonDeImpuestos.objects.filter(operation=op).first()
        if renglon is None:
            if enlazar_renglon_de_impuestos(op, request.user) is not None:
                puestos += 1
            continue
        if not renglon.en_la_hoja:
            renglon.en_la_hoja  = True
            renglon.quitado_en  = None
            renglon.quitado_por = None
            renglon.save(update_fields=['en_la_hoja', 'quitado_en',
                                        'quitado_por', 'updated_at'])
            devueltos += 1

    partes = []
    if puestos:
        partes.append(_('%(n)s added to the sheet') % {'n': puestos})
    if devueltos:
        partes.append(_('%(n)s put back') % {'n': devueltos})
    if no_entradas:
        partes.append(_('%(n)s skipped: only entries pay duties')
                      % {'n': no_entradas})
    if sin_cliente:
        partes.append(_('%(n)s skipped: no customer') % {'n': sin_cliente})
    if not partes:
        return HttpResponse(msg_exito(_('They were already on the sheet.')))
    return HttpResponse(msg_exito(' · '.join(str(p) for p in partes)))


def _cerrar_los_que_ya_terminaron(renglones):
    """
    Saca de la hoja los embarques cuyo pedimento ya esta pagado.

    Se hace al leer la hoja y no al ocurrir el pago o el cruce porque asi no
    depende de que alguien pase por la pantalla correcta: cualquiera que abra
    la hoja la deja al dia, y un renglon que se quedo dentro por un camino que
    no se contemplo se cierra en cuanto alguien la mira.

    Devuelve los que siguen en la hoja.
    """
    ahora = timezone.now()
    siguen = []
    cerrados = []
    for r in renglones:
        # Con `cerrado_en` puesto y en la hoja es que alguien lo devolvio a
        # mano despues de cerrarse: se respeta y no se vuelve a sacar.
        if r.cerrado_en is None and r.ya_termino:
            r.en_la_hoja = False
            r.cerrado_en = ahora
            cerrados.append(r)
        else:
            siguen.append(r)
    if cerrados:
        RenglonDeImpuestos.objects.bulk_update(
            cerrados, ['en_la_hoja', 'cerrado_en'])
    return siguen


def _renglones_de_la_hoja(tenant, cliente):
    """
    Los renglones de la hoja de un cliente, en el orden en que se leen.

    Lo usan las tres salidas -- la pantalla, el PDF y el correo --, porque una
    hoja que se imprime distinta de como se ve no es la misma hoja.
    """
    parametros = ParametrosDeImpuestos.vigentes(tenant)
    # El pedimento y la factura de cada embarque se traen de una vez: antes
    # cada renglon los preguntaba por su lado, varias veces, y la hoja de un
    # cliente con 300 embarques hacia mas de 600 consultas.
    renglones = list(RenglonDeImpuestos.objects
                     .filter(tenant=tenant, customer=cliente, en_la_hoja=True)
                     .select_related('operation', 'carrier', 'customer', 'tenant')
                     .prefetch_related(
                         Prefetch('operation__renglones_de_pedimento',
                                  queryset=PedimentoBundle.objects
                                  .select_related('pedimento')
                                  .order_by('operation__custom_id', 'pk')),
                         Prefetch('operation__documents',
                                  queryset=OperationDocument.objects.filter(
                                      ranura=OperationDocument.RANURA_FACTURA_COMERCIAL),
                                  to_attr='_facturas_comerciales'))
                     .order_by('-created_at'))
    renglones = _cerrar_los_que_ya_terminaron(renglones)
    # Los parametros de cada fecha, elegidos en memoria: una consulta para
    # toda la hoja en vez de una por renglon.
    elegir = ParametrosDeImpuestos.selector(tenant)

    total = Decimal('0')
    for r in renglones:
        r.estimado = r.estimar(elegir)
        if r.estimado:
            total += r.estimado

    orden = {RenglonDeImpuestos.NO_HA_LLEGADO: 3, RenglonDeImpuestos.ETA: 3,
             RenglonDeImpuestos.ELAB_PED: 0, RenglonDeImpuestos.EN_REVISION: 1,
             RenglonDeImpuestos.LISTO_PAGO: 2, RenglonDeImpuestos.PAGADO: 4}
    renglones.sort(key=lambda r: (0 if not r.tiene_factura else 1,
                                  orden.get(r.status, 5)))
    return renglones, total, parametros


def _cliente_de_la_hoja(request, tenant, profile, origen=None):
    """El cliente cuya hoja se pide, comprobando que quien pide pueda verla."""
    if profile.is_customer():
        cliente = getattr(profile, 'customer', None)
        if cliente is None or cliente.tenant_id != tenant.pk:
            raise Http404
        return cliente
    datos = origen if origen is not None else request.GET
    cliente = Catalog.objects.filter(pk=datos.get('customer'), tenant=tenant,
                                     category='CUSTOMER').first()
    if cliente is None:
        raise Http404
    return cliente


@login_required
def impuestos_pdf(request):
    """
    La hoja en papel, para imprimirla o guardarla.

    Sale de los mismos renglones que la pantalla y en el mismo orden: una hoja
    que se imprime distinta de como se ve no sirve para hablar por telefono
    mirando los dos el mismo papel.
    """
    from .utils import generar_pdf_hoja_de_impuestos
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)
    cliente = _cliente_de_la_hoja(request, tenant, profile)

    renglones, total, parametros = _renglones_de_la_hoja(tenant, cliente)
    with notifications.en_el_idioma_de(cliente):
        pdf = generar_pdf_hoja_de_impuestos(tenant, cliente, renglones, total,
                                            parametros)

    respuesta = HttpResponse(pdf, content_type='application/pdf')
    nombre = 'impuestos-%s-%s.pdf' % (
        slugify(cliente.name) or 'cliente',
        timezone.localdate().strftime('%Y%m%d'))
    respuesta['Content-Disposition'] = 'attachment; filename="%s"' % nombre
    return respuesta


@login_required
@require_POST
def impuestos_email(request):
    """
    La hoja al correo del cliente, con el PDF adjunto.

    Es lo que hoy se hace copiando el Excel a un correo. El destinatario se
    propone del catalogo pero se puede cambiar antes de mandar, porque quien
    pregunta por los impuestos no siempre es quien recibe los avisos.
    """
    from .utils import generar_pdf_hoja_de_impuestos
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)
    if profile.is_customer():
        raise Http404
    cliente = _cliente_de_la_hoja(request, tenant, profile, origen=request.POST)

    destinos = []
    for parte in (request.POST.get('para') or '').replace(';', ',').split(','):
        parte = parte.strip()
        if parte and parte not in destinos:
            destinos.append(parte)
    volver = f"{reverse('impuestos_panel')}?customer={cliente.pk}"
    if not destinos:
        request.session['error_de_impuestos'] = str(
            _('Type at least one address to send it to.'))
        return redirect(volver)

    renglones, total, parametros = _renglones_de_la_hoja(tenant, cliente)
    if not renglones:
        request.session['error_de_impuestos'] = str(
            _('There is nothing to send: the sheet is empty.'))
        return redirect(volver)

    # El documento y el correo van en el idioma del cliente, que es quien los
    # lee, y no en el de quien pulsa el boton.
    try:
        with notifications.en_el_idioma_de(cliente):
            pdf = generar_pdf_hoja_de_impuestos(tenant, cliente, renglones,
                                                total, parametros)
            asunto = _('Shipment report and duty estimate') + ' · ' + cliente.name
            cuerpo = _('Attached is your shipment report with the estimated '
                       'duties.') + '\n\n'
            cuerpo += _('Shipments included: %(n)s') % {'n': len(renglones)} + '\n'
            cuerpo += _('Estimate at working exchange rate %(tc)s. It is not a '
                        'settlement.') % {'tc': parametros.tipo_de_cambio} + '\n\n'
            cuerpo += _('Kind regards,') + '\n' + tenant.name
        de, responder = notifications.remitente_de(tenant)
        correo = EmailMessage(subject=asunto, body=cuerpo, to=destinos,
                              cc=_get_cc_emails(tenant),
                              from_email=de, reply_to=responder)
        correo.attach('impuestos.pdf', pdf, 'application/pdf')
        notifications.enviar_y_registrar(
            correo, 'TAX_SHEET', tenant=tenant, customer=cliente,
            triggered_by=request.user)
        request.session['aviso_de_impuestos'] = str(
            _('Sheet sent to %(quien)s.') % {'quien': ', '.join(destinos)})
    except Exception as e:
        request.session['error_de_impuestos'] = str(
            _('Could not send: %(error)s') % {'error': e})
    return redirect(volver)


@login_required
@require_POST
def renglon_manual(request):
    """
    Una linea tecleada a mano, para el embarque que todavia no ha llegado.

    Los demas renglones entran solos: se captura la entrada y el renglon
    aparece. Este no puede, porque no hay nada que capturar todavia -- la
    mercancia viene en camino --, asi que el pedido y el impuesto se escriben
    aqui. El impuesto va tal cual se teclea y no se calcula: sin factura y sin
    proforma no hay valor del que sacarlo.

    Cuando la mercancia llegue y se capture la entrada, el renglon se enlaza
    solo con ella por el numero de pedido y deja de estar suelto.
    """
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)
    if profile.is_customer():
        raise Http404
    cliente = _cliente_de_la_hoja(request, tenant, profile, origen=request.POST)

    pedido = (request.POST.get('po_order') or '').strip()
    volver = f"{reverse('impuestos_panel')}?customer={cliente.pk}"
    if not pedido:
        request.session['error_de_impuestos'] = str(
            _('The line needs an order number.'))
        return redirect(volver)

    crudo = (request.POST.get('impuesto') or '').strip()
    try:
        impuesto = Decimal(crudo) if crudo else None
    except InvalidOperation:
        request.session['error_de_impuestos'] = str(
            _('"%(x)s" is not an amount.') % {'x': crudo[:20]})
        return redirect(volver)

    # La factura viene puesta en SI en el formulario: si se esta dando de alta
    # la linea es porque el cliente ya mando la factura. Aun asi se lee lo que
    # llega, que para eso es una casilla y no un supuesto.
    factura = (request.POST.get('factura') or '').strip().lower()

    RenglonDeImpuestos.objects.create(
        tenant=tenant, customer=cliente,
        po_order=pedido,
        status_manual=(request.POST.get('status') or '').strip(),
        factura_manual=(factura == 'si') if factura else None,
        pedimento_manual=(request.POST.get('pedimento') or '').strip(),
        impuesto_reportado=impuesto,
        updated_by=request.user)
    return redirect(volver)


@login_required
def renglon_calculo(request, pk):
    """
    De que se compone la cifra. Lo del tenant y el agente aduanal.

    Aqui esta la cadena entera del Excel -- lo que se teclea arriba y lo que
    sale abajo -- y el recuadro que mide el colchon del tipo de cambio. El
    cliente no entra: el colchon es una decision de la casa, y enseñarselo
    seria enseñarle de cuanto se le esta pidiendo de mas.

    Contesta de dos maneras con el mismo contenido. A la hoja le devuelve solo
    el cajon, que es el camino normal: se despliega bajo el renglon y la hoja
    no se mueve. A quien abra la direccion en el navegador le devuelve la
    pantalla completa, que envuelve ese mismo cajon -- asi el enlace de siempre
    sigue llevando a alguna parte y no hay dos versiones del formulario que
    mantener.
    """
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)
    if profile.is_customer():
        raise Http404
    renglon = get_object_or_404(
        RenglonDeImpuestos.objects.select_related('operation', 'customer',
                                                  'tenant'),
        pk=pk, tenant=tenant)

    parametros = ParametrosDeImpuestos.vigentes(tenant, renglon.fecha_reportado)
    # La cuenta se pinta siempre, tambien sin valor: el guion del cajon la
    # rehace mientras se teclea, y necesita las casillas puestas para
    # rellenarlas. Sin valor se esconde y se dice que falta el dato.
    cuenta = renglon.calcular(parametros)

    # Lo pide el guion de la hoja, no el navegador: entonces va el cajon solo.
    en_la_hoja = request.headers.get('X-Requested-With') == 'fetch'

    contexto = {
        'renglon': renglon,
        'cliente': renglon.customer,
        'profile': profile,
        'parametros': parametros,
        'cuenta': cuenta,
        'hay_valor': bool(renglon.valor_mercancia),
        # El margen en por ciento, para los textos: "15 %" y no "0.1500".
        'margen_pct': parametros.margen_estimado * 100,
        'desde': 'cajon' if en_la_hoja else 'pantalla',
    }
    if en_la_hoja:
        return render(request, 'warehouse/partials/calculo.html', contexto)
    contexto['error'] = request.session.pop('error_de_impuestos', None)
    return render(request, 'warehouse/impuestos_calculo.html', contexto)


@login_required
def pedimento_ranuras(request):
    """
    Las ranuras de envio del pedimento, como las quiere este tenant.

    Que ranuras hay, cuales son obligatorias -- frenan el envio a revision y
    se pintan en rojo mientras estan vacias -- y en que orden salen. Tambien
    se agregan ranuras propias para papeles que su agente aduanal pide y que
    no estan entre las de fabrica.

    Todo vive en un solo formulario: las flechas, quitar y agregar guardan
    tambien las casillas, para que nadie pierda lo marcado por mover una.

    Solo la casa de nivel gerente para arriba; el staff y el cliente, 404.
    """
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)
    if not profile.is_home():
        raise Http404

    volver = (request.GET.get('customer') or request.POST.get('customer') or '').strip()
    solo = (request.GET.get('solo') or request.POST.get('solo') or '').strip()
    ranuras = RanuraDePedimento.de_tenant(tenant)
    errores = []

    if request.method == 'POST':
        p = request.POST
        for r in ranuras:
            r.activa = bool(p.get(f'activa_{r.pk}'))
            r.obligatoria = r.activa and bool(p.get(f'obligatoria_{r.pk}'))
            if r.propia:
                nombre = (p.get(f'nombre_{r.pk}') or '').strip()[:60]
                if nombre:
                    r.nombre = nombre
                # Quien la sube: solo se cambia si el formulario lo trae, para
                # que un POST viejo sin el campo no la regrese a la empresa.
                quien = p.get(f'quien_{r.pk}')
                if quien in ('empresa', 'cliente'):
                    r.de_cliente = quien == 'cliente'
            r.save(update_fields=['activa', 'obligatoria', 'nombre', 'de_cliente'])

        mover = p.get('mover', '')
        if ':' in mover:
            pk, hacia = mover.split(':', 1)
            idx = next((i for i, r in enumerate(ranuras) if str(r.pk) == pk), None)
            otro = None if idx is None else idx + (-1 if hacia == 'arriba' else 1)
            if idx is not None and 0 <= otro < len(ranuras):
                ranuras[idx], ranuras[otro] = ranuras[otro], ranuras[idx]
            for i, r in enumerate(ranuras):
                if r.orden != i:
                    r.orden = i
                    r.save(update_fields=['orden'])

        quitar = p.get('quitar', '')
        if quitar:
            r = next((r for r in ranuras if str(r.pk) == quitar and r.propia), None)
            if r is not None:
                # Si ya tiene archivos no se borra: se apaga. Borrarla dejaria
                # esos archivos en una ranura sin nombre.
                if PedimentoDocument.objects.filter(
                        pedimento__tenant=tenant, ranura=r.clave).exists():
                    r.activa = r.obligatoria = False
                    r.save(update_fields=['activa', 'obligatoria'])
                    request.session['aviso_de_ranuras'] = str(
                        _('"%(nombre)s" already has files, so it was turned off instead of removed.')
                        % {'nombre': r.nombre})
                else:
                    r.delete()

        # Un nombre escrito se agrega aunque se pulse Guardar o Enter: dejarlo
        # tecleado y perderlo seria peor que agregarlo.
        nombre = (p.get('nueva') or '').strip()[:60]
        if 'agregar' in p or nombre:
            if not nombre:
                errores.append(_('Type the name of the new slot.'))
            else:
                n = 1
                claves = set(RanuraDePedimento.objects.filter(tenant=tenant)
                             .values_list('clave', flat=True))
                while f'EXTRA_{n}' in claves:
                    n += 1
                RanuraDePedimento.objects.create(
                    tenant=tenant, clave=f'EXTRA_{n}', nombre=nombre, propia=True,
                    obligatoria=bool(p.get('nueva_obligatoria')),
                    de_cliente=p.get('nueva_quien') == 'cliente',
                    orden=len(ranuras))

        if not errores:
            request.session.setdefault(
                'aviso_de_ranuras', str(_('Slots saved.')))
            destino = reverse('pedimento_ranuras')
            params = '&'.join(f'{k}={v}' for k, v in
                              (('customer', volver), ('solo', solo)) if v)
            if params:
                destino += '?' + params
            return redirect(destino)
        ranuras = RanuraDePedimento.de_tenant(tenant)

    if volver:
        regreso = f"{reverse('pedimentos_panel')}?customer={volver}"
        if solo:
            regreso += f'&solo={solo}'
    else:
        regreso = reverse('cruces_panel')
    return render(request, 'warehouse/pedimento_ranuras.html', {
        'ranuras': ranuras,
        'errores': errores,
        'volver': volver,
        'solo': solo,
        'regreso': regreso,
        'aviso': request.session.pop('aviso_de_ranuras', None),
    })


@login_required
def impuestos_parametros(request):
    """
    Los numeros del calculo que pone la casa: tipo de cambio, prevalidacion,
    las dos tasas del DTA, y el margen y el redondeo del estimado.

    Hasta el 12 nov 2026 no habia donde cambiarlos y todo corria con los
    valores por omision. Guardar **no pisa** la fila vigente: crea otra que
    vale desde la fecha que se elija. Es lo que protege los estimados ya dados
    -- un calculo de marzo sigue con la cuota de marzo --, y por eso tampoco se
    acepta una fecha pasada: seria reescribir hacia atras lo que ya se le dijo
    al cliente.

    El cliente no entra: el margen y el tipo de cambio alto son justo lo que
    no se le enseña.
    """
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)
    if profile.is_customer():
        raise Http404

    hoy = timezone.localdate()
    vigentes = ParametrosDeImpuestos.vigentes(tenant)
    volver = (request.GET.get('customer') or request.POST.get('customer') or '').strip()
    errores = []

    if request.method == 'POST':
        p = request.POST

        def dec(nombre):
            try:
                crudo = (p.get(nombre) or '').strip().replace(',', '')
                return Decimal(crudo) if crudo else None
            except InvalidOperation:
                return None

        tc       = dec('tipo_de_cambio')
        prev     = dec('prevalidacion')
        dta_sin  = dec('dta_sin_tmec')
        dta_con  = dec('dta_con_tmec')
        margen   = dec('margen_pct')
        redondeo = dec('redondeo_estimado')
        try:
            desde = date.fromisoformat((p.get('vigente_desde') or '').strip()) \
                if (p.get('vigente_desde') or '').strip() else hoy
        except ValueError:
            desde = None

        if tc is None or tc <= 0:
            errores.append(_('The exchange rate has to be a number above zero.'))
        if prev is None or prev < 0:
            errores.append(_('The pre-validation fee has to be zero or more.'))
        for valor in (dta_sin, dta_con):
            if valor is None or not (0 <= valor < 1):
                errores.append(_('The DTA rates are fractions between 0 and 1: 0.008 and not 8.'))
                break
        if margen is None or not (0 <= margen <= 100):
            errores.append(_('The margin is a percentage between 0 and 100.'))
        if redondeo is None or redondeo < 0:
            errores.append(_('The rounding step has to be zero or more.'))
        if desde is None:
            errores.append(_('The date is not valid.'))
        elif desde < hoy:
            errores.append(_('The date cannot be in the past: it would change estimates already given.'))

        if not errores:
            ParametrosDeImpuestos.objects.create(
                tenant=tenant, vigente_desde=desde, tipo_de_cambio=tc,
                prevalidacion=prev, dta_sin_tmec=dta_sin, dta_con_tmec=dta_con,
                margen_estimado=(margen / 100).quantize(Decimal('0.0001')),
                redondeo_estimado=redondeo, created_by=request.user)
            request.session['aviso_de_impuestos'] = str(
                _('Calculation settings saved, valid from %(fecha)s.')
                % {'fecha': desde.strftime('%d/%m/%Y')})
            destino = reverse('impuestos_parametros')
            if volver:
                destino += f'?customer={volver}'
            return redirect(destino)

    historico = (ParametrosDeImpuestos.objects.filter(tenant=tenant)
                 .select_related('created_by')
                 .order_by('-vigente_desde', '-created_at')[:30])
    return render(request, 'warehouse/impuestos_parametros.html', {
        'vigentes': vigentes,
        'margen_pct': vigentes.margen_estimado * 100,
        'historico': historico,
        'hoy': hoy,
        'errores': errores,
        'datos': request.POST if errores else None,
        'volver': volver,
        'aviso': request.session.pop('aviso_de_impuestos', None),
    })


@login_required
@require_POST
def renglon_quitar(request, pk):
    """
    Sacar un renglon de la hoja, que no es borrarlo.

    El embarque sigue en bodega, en operaciones y en su pedimento. Lo unico que
    pasa es que deja de aparecer en la hoja. Por eso lo puede hacer tambien el
    cliente: la hoja es suya, y equivocarse ordenandola no puede costar una
    entrada capturada.
    """
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)
    renglon = get_object_or_404(RenglonDeImpuestos, pk=pk, tenant=tenant)
    if profile.is_customer() and \
       renglon.customer_id != getattr(profile.customer, 'pk', None):
        raise Http404

    renglon.en_la_hoja  = False
    renglon.quitado_en  = timezone.now()
    renglon.quitado_por = request.user
    renglon.save(update_fields=['en_la_hoja', 'quitado_en', 'quitado_por',
                                'updated_at'])
    return redirect(f"{reverse('impuestos_panel')}?customer={renglon.customer_id}")


@login_required
@require_POST
def renglon_devolver(request, pk):
    """Volver a poner en la hoja un renglon que se habia quitado."""
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)
    renglon = get_object_or_404(RenglonDeImpuestos, pk=pk, tenant=tenant)
    if profile.is_customer() and \
       renglon.customer_id != getattr(profile.customer, 'pk', None):
        raise Http404

    renglon.en_la_hoja  = True
    renglon.quitado_en  = None
    renglon.quitado_por = None
    # Si ya esta pagado, la marca de cierre se queda (o se pone): es la que
    # dice "esto se devolvio a proposito", y sin ella el siguiente que abra la
    # hoja lo sacaria otra vez y el boton pareceria roto. Si no esta pagado,
    # se limpia y el renglon vuelve a cerrarse solo cuando se pague.
    renglon.cerrado_en  = ((renglon.cerrado_en or timezone.now())
                           if renglon.ya_termino else None)
    renglon.save(update_fields=['en_la_hoja', 'quitado_en', 'quitado_por',
                                'cerrado_en', 'updated_at'])
    return redirect(f"{reverse('impuestos_panel')}?customer={renglon.customer_id}")


@login_required
def impuestos_quitados(request):
    """Los renglones que se sacaron de la hoja, para volver a ponerlos."""
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)

    if profile.is_customer():
        cliente = getattr(profile, 'customer', None)
    else:
        cliente = Catalog.objects.filter(pk=request.GET.get('customer'),
                                         tenant=tenant,
                                         category='CUSTOMER').first()
    if cliente is None:
        raise Http404

    # Por la fecha en que salieron, sea quien sea quien los sacara: los que
    # se cerraron solos no tienen `quitado_en`, y ordenar solo por ese campo
    # los mandaba todos juntos a un extremo de la lista.
    from django.db.models.functions import Coalesce
    renglones = (RenglonDeImpuestos.objects
                 .filter(tenant=tenant, customer=cliente, en_la_hoja=False)
                 .select_related('operation', 'quitado_por')
                 .annotate(salio_en=Coalesce('quitado_en', 'cerrado_en'))
                 .order_by('-salio_en'))
    return render(request, 'warehouse/impuestos_quitados.html', {
        'cliente': cliente,
        'profile': profile,
        'renglones': renglones,
    })


@login_required
@require_POST
def _de_vuelta_a_la_hoja(request, renglon, guardado=False):
    """
    La hoja del cliente despues de guardar un renglon.

    Si se guardo, el cajon **se queda cerrado** y la hoja baja a ese renglon y
    hace destellar su estimado (`guardado`): es la cifra que se queria ver al
    darle a Guardar, y con el cajon abierto encima quedaba tapada. Si no se
    pudo guardar -- un valor mal escrito -- el cajon se reabre (`abierto`) para
    corregirlo sin tener que buscar la fila.

    Los dos van en la direccion y no en la sesion para que sea un sitio al que
    se puede volver: recargar la pagina enseña lo mismo.
    """
    destino = f"{reverse('impuestos_panel')}?customer={renglon.customer_id}"
    if guardado:
        destino += f'&guardado={renglon.pk}'
    elif request.POST.get('desde') == 'cajon':
        destino += f'&abierto={renglon.pk}'
    return destino


def renglon_guardar(request, pk):
    """
    Guardar lo que se tecleo en un renglon de la hoja.

    La casilla del valor acepta una cuenta -- `500+700`, para el embarque que
    trae dos facturas -- y se guarda **la cuenta**, no solo el total: quien
    vuelva en octubre tiene que ver de donde salio el numero.

    Se vuelve siempre a la hoja, y cuando el formulario venia del cajon se
    vuelve con el cajon abierto en el mismo renglon. Recargar la hoja entera no
    es pereza: al guardar cambian tres cosas a la vez -- la cifra del renglon,
    el total de abajo y el simulador del tipo de cambio -- y refrescarlas por
    separado es la manera de que alguna se quede diciendo lo que ya no es.
    """
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)
    if profile.is_customer():
        raise Http404
    renglon = get_object_or_404(RenglonDeImpuestos, pk=pk, tenant=tenant)

    expresion = (request.POST.get('valor') or '').strip()
    try:
        valor = impuestos.resolver_expresion(expresion)
    except impuestos.ExpresionInvalida:
        request.session['error_de_impuestos'] = str(
            _('"%(x)s" is not a sum. Type a number, or an addition like 500+700.')
            % {'x': expresion[:40]})
        return redirect(_de_vuelta_a_la_hoja(request, renglon))

    # Si el valor cambia se guarda el anterior: en tres meses eso dice cuanto
    # se despegan las proformas de cada proveedor de la factura de verdad.
    if valor is not None and renglon.valor_mercancia is not None \
       and valor != renglon.valor_mercancia:
        renglon.valor_anterior = renglon.valor_mercancia

    renglon.valor_expresion = expresion
    renglon.valor_mercancia = valor

    def dec(nombre):
        try:
            crudo = (request.POST.get(nombre) or '').strip()
            return Decimal(crudo) if crudo else None
        except InvalidOperation:
            return None

    for campo in ('fletes', 'incrementables'):
        if campo in request.POST:
            setattr(renglon, campo, dec(campo))
    if 'tasa_igi' in request.POST:
        renglon.tasa_igi = dec('tasa_igi') or Decimal('0')
    if 'tmec_present' in request.POST:
        renglon.aplica_tmec = bool(request.POST.get('aplica_tmec'))
    if 'impuesto_reportado' in request.POST:
        # El redondeo es de la casa: siempre hacia arriba y a numero cerrado.
        # El sistema calcula y propone, nunca decide ni redondea por su cuenta.
        renglon.impuesto_reportado = dec('impuesto_reportado')

    renglon.updated_by = request.user
    renglon.save()
    return redirect(_de_vuelta_a_la_hoja(request, renglon, guardado=True))


# ═══════════════════════════════════════════════════════════════════════════
#  LAS TAREAS DE CRUCE
# ═══════════════════════════════════════════════════════════════════════════
#
# La tarea junta lo que ya esta listo y lo mete en un camion un dia concreto.
# Se puede armar incompleta -- con embarques sin pedimento y con la factura sin
# llegar -- porque no bloquea nada por estarlo: lo que hace es enseñar una
# cuenta atras y meter esa falta en la hoja de impuestos, que es donde el
# cliente la lee todos los dias.


def _versionar_orden(tarea, usuario=None):
    """
    Sube la orden de carga a la version siguiente, si es que habia una.

    Cualquier cambio en la tarea despues de emitida la sube a v2 y marca la
    anterior como obsoleta. Va en un solo sitio y no repartido por cada vista:
    la accion que se olvidara de llamarlo seria la que deja circulando un papel
    que ya no es verdad, que es el problema entero.
    """
    if tarea.ordenes.exists():
        return emitir_orden_de_carga(tarea, usuario)
    return None


def _cruce_del_tenant(request, pk):
    """La tarea `pk` si es de esta empresa, y si quien mira puede verla."""
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)
    tarea = get_object_or_404(CrossingTask, pk=pk, tenant=tenant)
    if profile.is_customer() and \
       tarea.customer_id != getattr(profile.customer, 'pk', None):
        raise Http404
    return tarea


def _url_de_tarea(tarea, ancla=None):
    """
    La pantalla de una tarea de cruce: solo esa, no todas las del cliente.

    Sin ancla empieza arriba: como sale sola, saltar a ella bajaba la pantalla.
    El ancla solo para volver a una parte de la tarea, como la entrega.
    """
    url = (f"{reverse('cruces_panel')}?customer={tarea.customer_id}"
           f"&tarea={tarea.pk}")
    return f"{url}#{ancla}-{tarea.pk}" if ancla else url


def _contexto_de_cruces(request, cliente_pk=None, error=None):
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)

    clientes = Catalog.objects.filter(
        tenant=tenant, category='CUSTOMER', active=True).order_by('name')
    if profile.is_customer():
        clientes = clientes.filter(pk=getattr(profile.customer, 'pk', None))
        cliente = clientes.first()
    else:
        pedido = cliente_pk if cliente_pk is not None else request.GET.get('customer')
        cliente = clientes.filter(pk=pedido).first() if pedido else None

    # Lo que dejo dicho una accion de los documentos de entrega al volver.
    if error is None:
        error = request.session.pop('error_de_cruces', None)
    aviso = request.session.pop('aviso_de_cruces', None)

    contexto = {
        'clientes': clientes,
        'cliente': cliente,
        'profile': profile,
        'aviso': aviso,
        'es_cliente': profile.is_customer(),
        'motivos': CambioDeDiaDeCruce.MOTIVOS,
        'error': error,
        'hoy': timezone.localdate(),
        # El -A recien creado, para avisar que necesita sus etiquetas.
        'separada': (WarehouseOperation.objects
                     .filter(pk=request.GET.get('separada'), tenant=tenant).first()
                     if (request.GET.get('separada') or '').isdigit() else None),
    }
    if cliente is None:
        if not profile.is_customer():
            contexto.update(_todos_los_cruces(tenant))
        return contexto

    # Al entrar a una tarea desde la lista se ve solo esa, no todas las del
    # cliente.
    una = request.GET.get('tarea') or ''
    filtro = {'pk': int(una)} if una.isdigit() else {}
    contexto['una_tarea'] = bool(filtro)
    tareas = list(CrossingTask.objects
                  .filter(tenant=tenant, customer=cliente, **filtro)
                  .exclude(estado=CrossingTask.CANCELADA)
                  # Las entregadas antes de hoy ya son cruces realizados.
                  .exclude(CrossingTask.filtro_realizadas())
                  .prefetch_related('renglones__operation__renglon_de_impuestos',
                                    'renglones__operation__renglones_de_pedimento__pedimento',
                                    'cambios_de_dia')
                  .order_by('fecha_de_cruce'))

    libres = _libres_del_cliente(tenant, cliente)

    for tarea in tareas:
        # El impuesto aproximado de cada embarque, el mismo que dice su hoja,
        # para que el cliente tenga junto lo que cruza y lo que va a pagar. Un
        # parcial lleva la cifra entera: el pedimento se paga completo aunque
        # cruce en dos camiones.
        tarea.filas = list(tarea.renglones.all())
        tarea.impuesto_total = Decimal('0')
        tarea.sin_impuesto = 0
        # Cada pedimento de la tarea lleva un color, el mismo en todos sus
        # renglones, para que se vea de un golpe que embarques van juntos. Y
        # cada uno es un enlace a su pedimento: desde que no hay pestana de
        # Pedimentos, a ellos se entra desde aqui.
        # El que solo trae el numero tecleado en la entrada tambien lleva
        # color: dos embarques con el mismo numero van en el mismo pedimento.
        colores = {}

        def _color(llave):
            return colores.setdefault(llave, len(colores) % 4)

        for fila in tarea.filas:
            fila.pedimentos = []
            for enlace in fila.operation.renglones_de_pedimento.all():
                ped = enlace.pedimento
                if ped.pk not in [p.pk for p in fila.pedimentos]:
                    ped.color = _color(('armado', ped.pk))
                    fila.pedimentos.append(ped)
            fila.pedimento_texto = _pedimento_que_ampara(fila.operation)
            if fila.pedimentos:
                fila.color = fila.pedimentos[0].color
            elif fila.pedimento_texto:
                fila.color = _color(('tecleado', fila.pedimento_texto))
            else:
                fila.color = None
            hoja = getattr(fila.operation, 'renglon_de_impuestos', None)
            fila.impuesto = hoja.impuesto_estimado if hoja else None
            if fila.impuesto:
                tarea.impuesto_total += fila.impuesto
            else:
                tarea.sin_impuesto += 1
        # Los pedidos van en la linea del numero de la tarea: el pedido es el
        # dato con el que el cliente reconoce su mercancia.
        tarea.pedidos = []
        for fila in tarea.filas:
            po = (fila.operation.po_order or '').strip()
            if po and po not in tarea.pedidos:
                tarea.pedidos.append(po)
            fila.en_revision = any(p.estado == Pedimento.EN_REVISION
                                   for p in fila.pedimentos)
            # El estado de su pedimento, con de quien es la pelota. El embarque
            # que aun no tiene pedimento armado esta en manos de la casa.
            if fila.pedimentos:
                fila.estados = [(p.estado_corto, p.es_turno_del_cliente)
                                for p in fila.pedimentos]
            else:
                fila.estados = [(Pedimento.texto_corto(
                    Pedimento.ELAB_PED, tenant, cliente), False)]
        # La tarea se lee por pedimento: cada pedimento es UN renglon, y sus
        # pedidos van todos en la misma celda. El pedimento es el armado; si
        # no lo hay, el numero tecleado en la entrada. Solo la entrada sin
        # ninguno de los dos va sola en su renglon.
        grupos = {}
        for fila in tarea.filas:
            if fila.pedimentos:
                llave = ('armado',) + tuple(p.pk for p in fila.pedimentos)
            elif fila.pedimento_texto:
                llave = ('tecleado', fila.pedimento_texto)
            else:
                llave = ('solo', fila.pk)
            if llave not in grupos:
                grupos[llave] = {'pedimentos': fila.pedimentos,
                                 'pedimento_texto': fila.pedimento_texto,
                                 'operation': fila.operation,
                                 'color': fila.color,
                                 'estados': fila.estados,
                                 'filas': [], 'bultos': 0, 'de': 0,
                                 'impuesto': None}
            g = grupos[llave]
            g['filas'].append(fila)
            g['bultos'] += fila.bultos_que_van
            g['de'] += fila.operation.bundle_qty or 0
            if fila.impuesto:
                g['impuesto'] = (g['impuesto'] or Decimal('0')) + fila.impuesto
        for g in grupos.values():
            g['es_parcial'] = g['bultos'] < g['de']
            g['ultima'] = max(g['filas'], key=lambda f: f.added_at or timezone.now())
        tarea.grupos = list(grupos.values())
        # Para la linea que explica que al pedimento se entra tocando su numero.
        tarea.con_pedimento_armado = any(g.get('pedimentos') for g in tarea.grupos)
        # El embarque es el pedimento: los que aun no tienen cifra se cuentan
        # por renglon, no por entrada.
        tarea.sin_impuesto = sum(1 for g in tarea.grupos if not g['impuesto'])
        armados = {p.pk: p for fila in tarea.filas for p in fila.pedimentos}
        tarea.en_revision = sum(1 for p in armados.values()
                                if p.estado == Pedimento.EN_REVISION)
        # El aviso de "toca Ingresar" solo mientras haya un pedimento que la
        # casa tenga que cargar y mandar: en borrador o con correcciones.
        tarea.hay_que_mandar = any(
            p.estado in (Pedimento.BORRADOR, Pedimento.CORRECCIONES)
            for p in armados.values())
        tarea.sin_factura = tarea.operaciones_sin_factura
        tarea.dias = tarea.dias_para_el_cruce
        tarea.dias_de_atraso = max(-tarea.dias, 0)
        preparar_entrega(tarea, request.user)
        tarea.libres = libres
        # La orden de carga vigente y lo que impide emitirla. El boton se pinta
        # atenuado con el motivo escrito al lado, no encendido dando error.
        tarea.orden = tarea.ordenes.order_by('-version').first()
        tarea.faltan_para_orden = LoadOrder.faltantes_para_emitir(tarea)
        tarea.cuadre = tarea.orden.cuadre() if tarea.orden else None
        # Las remisiones de la orden vigente, y los pedimentos que todavia no
        # van en ninguna: con eso se emite la siguiente.
        tarea.remisiones_vigentes = (list(tarea.orden.remisiones.order_by('emitida_en'))
                                     if tarea.orden else [])
        tarea.sin_remision = Remision.por_pedimento(Remision.pendientes_de(tarea.orden))
        tarea.transfer_previo = (tarea.remisiones_vigentes[-1]
                                 if tarea.remisiones_vigentes else
                                 (tarea.camion if tarea.camion_id else None))
        # El camion compartido, solo para la casa.
        if not profile.is_customer():
            tarea.companeras_lista = list(tarea.companeras())
            tarea.candidatas_camion = (list(_candidatas_para_camion(tarea))
                                       if not tarea.camion_id and
                                       tarea.estado in (CrossingTask.ABIERTA,
                                                        CrossingTask.CON_ORDEN)
                                       else [])

    contexto.update({'tareas': tareas, 'libres': libres})
    return contexto


def _todos_los_cruces(tenant):
    """
    Las tareas de cruce de todos los clientes, una por linea.

    La casa revisa cruces de varios clientes el mismo dia, y elegir uno en el
    selector, cerrar y elegir otro era dar una vuelta por cliente. Aqui el
    cliente deja de ser un paso previo y pasa a ser una columna con su color y
    un filtro. Cada linea lleva a la tarea completa, en la pantalla del cliente.

    Cada tarea dice tambien si le toca moverse a la casa -- para el interruptor
    "Solo lo que me toca" --, con la misma regla que ya usa el estado corto
    del pedimento.
    """
    tareas = list(CrossingTask.objects
                  .filter(tenant=tenant)
                  .exclude(estado=CrossingTask.CANCELADA)
                  .exclude(CrossingTask.filtro_realizadas())
                  .select_related('customer', 'tenant', 'camion')
                  .prefetch_related('renglones__operation__renglones_de_pedimento__pedimento')
                  .order_by('fecha_de_cruce', 'customer__name', 'custom_id'))

    for tarea in tareas:
        filas = list(tarea.renglones.all())
        tarea.n_embarques = len(filas)
        tarea.bultos = sum(f.bultos_que_van for f in filas)
        tarea.pedidos = []
        # Las entradas que lleva, para el titulo de su recuadro.
        tarea.entradas = [f.operation.custom_id for f in filas]
        pedimentos = {}
        sin_pedimento = 0
        for fila in filas:
            po = (fila.operation.po_order or '').strip()
            if po and po not in tarea.pedidos:
                tarea.pedidos.append(po)
            enlaces = list(fila.operation.renglones_de_pedimento.all())
            if not enlaces:
                sin_pedimento += 1
            for enlace in enlaces:
                pedimentos.setdefault(enlace.pedimento.pk, enlace.pedimento)
        # Los estados de sus pedimentos, sin repetir, con de quien es la
        # pelota. Lo que aun no tiene pedimento esta en manos de la casa.
        estados = []
        for ped in pedimentos.values():
            par = (ped.estado_corto, not ped.le_toca_a_la_casa)
            if par not in estados:
                estados.append(par)
        if sin_pedimento:
            par = (Pedimento.texto_corto(Pedimento.ELAB_PED, tenant,
                                         tarea.customer), False)
            if par not in estados:
                estados.append(par)
        tarea.estados = estados
        tarea.dias = tarea.dias_para_el_cruce
        tarea.dias_de_atraso = max(-tarea.dias, 0)

        # Lo mismo que dice el avance: si hay paso pendiente y no es del
        # cliente, es de la casa.
        tarea.me_toca = bool(tarea.paso_actual) and not tarea.le_toca_al_cliente

    clientes_con_tareas = []
    for tarea in tareas:
        if tarea.customer not in clientes_con_tareas:
            clientes_con_tareas.append(tarea.customer)
    clientes_con_tareas.sort(key=lambda c: (c.abbreviation or c.name or '').upper())

    # Por dia, y dentro del dia las tareas de un mismo camion juntas.
    dias = []
    for tarea in tareas:
        if not dias or dias[-1]['fecha'] != tarea.fecha_de_cruce:
            dias.append({'fecha': tarea.fecha_de_cruce, 'bloques': [], 'n': 0,
                         '_camiones': {}})
        dia = dias[-1]
        dia['n'] += 1
        if tarea.camion_id and tarea.camion.fecha_de_cruce == tarea.fecha_de_cruce:
            bloque = dia['_camiones'].get(tarea.camion_id)
            if bloque is None:
                bloque = {'camion': tarea.camion, 'tareas': [], 'bultos': 0}
                dia['_camiones'][tarea.camion_id] = bloque
                dia['bloques'].append(bloque)
            bloque['tareas'].append(tarea)
            bloque['bultos'] += tarea.bultos
        else:
            dia['bloques'].append({'camion': None, 'tareas': [tarea]})

    # El boton de cancelar del recuadro: solo si todas siguen sin cargar.
    se_cancela = (CrossingTask.ABIERTA, CrossingTask.CON_ORDEN)
    for dia in dias:
        for bloque in dia['bloques']:
            bloque['cancelable'] = all(t.estado in se_cancela
                                       for t in bloque['tareas'])

    hoy = timezone.localdate()
    return {
        'maniana': hoy + timedelta(days=1),
        'dias': dias,
        'todas': tareas,
        'clientes_con_tareas': clientes_con_tareas,
        'n_me_toca': sum(1 for t in tareas if t.me_toca),
        'n_hoy': sum(1 for t in tareas if t.fecha_de_cruce == hoy),
        'n_maniana': sum(1 for t in tareas
                         if t.fecha_de_cruce == hoy + timedelta(days=1)),
    }


@login_required
def cruces_panel(request):
    """Las tareas de cruce de un cliente."""
    return render(request, 'warehouse/cruces.html',
                  _contexto_de_cruces(request))


@login_required
def cruces_realizados(request):
    """
    Las tareas entregadas, desde el dia siguiente a la entrega. Es el archivo:
    se consultan, no se trabajan, asi que van en lista y sin botones.
    """
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)

    clientes = Catalog.objects.filter(
        tenant=tenant, category='CUSTOMER', active=True).order_by('name')
    tareas = (CrossingTask.objects
              .filter(tenant=tenant)
              .filter(CrossingTask.filtro_realizadas())
              .select_related('customer', 'tenant', 'created_by', 'entregada_por')
              .prefetch_related('renglones__operation__renglones_de_pedimento__pedimento')
              .order_by('-entregada_en'))
    if profile.is_customer():
        clientes = clientes.filter(pk=getattr(profile.customer, 'pk', None))
        cliente = clientes.first()
    else:
        pedido = request.GET.get('customer')
        cliente = clientes.filter(pk=pedido).first() if pedido else None
    if cliente is not None:
        tareas = tareas.filter(customer=cliente)
    elif profile.is_customer():
        tareas = tareas.none()

    buscar = (request.GET.get('q') or '').strip()
    if buscar:
        tareas = tareas.filter(
            Q(custom_id__icontains=buscar)
            | Q(renglones__operation__po_order__icontains=buscar)
            | Q(renglones__operation__custom_id__icontains=buscar)
            | Q(renglones__operation__renglones_de_pedimento__pedimento__ped_consecutivo__icontains=buscar)
        ).distinct()

    tareas, en_historico = acotar_cruces(request, tareas)

    LIMITE = 200
    tareas = list(tareas[:LIMITE + 1])
    hay_mas = len(tareas) > LIMITE
    tareas = tareas[:LIMITE]
    for t in tareas:
        filas = list(t.renglones.all())
        t.n_embarques = len(filas)
        t.pedidos = []
        t.lista_pedimentos = []
        for fila in filas:
            po = (fila.operation.po_order or '').strip()
            if po and po not in t.pedidos:
                t.pedidos.append(po)
            for enlace in fila.operation.renglones_de_pedimento.all():
                if enlace.pedimento not in t.lista_pedimentos:
                    t.lista_pedimentos.append(enlace.pedimento)

    return render(request, 'warehouse/cruces_realizados.html', {
        'clientes': clientes,
        'cliente': cliente,
        'es_cliente': profile.is_customer(),
        'tareas': tareas,
        'hay_mas': hay_mas,
        'buscar': buscar,
        'en_historico': en_historico,
        'periodo': request.GET.get('periodo', ''),
    })


def _cruces_con_error(request, cliente_pk, mensaje):
    return render(request, 'warehouse/cruces.html',
                  _contexto_de_cruces(request, cliente_pk, str(mensaje)),
                  status=422)


@login_required
@require_POST
def cruce_crear(request):
    """
    Una tarea nueva. La crean los dos: el cliente y la casa en su nombre.

    Lo correcto es que la cree el cliente, pero no falta quien llama por
    telefono. La tarea guarda quien la creo y lo enseña siempre, porque el dia
    que alguien reclame que se pidio cruzar, esa linea es la respuesta.
    """
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)

    if profile.is_customer():
        cliente = get_object_or_404(Catalog, pk=getattr(profile.customer, 'pk', None),
                                    tenant=tenant, category='CUSTOMER')
        origen = CrossingTask.LA_CREO_EL_CLIENTE
    else:
        cliente = get_object_or_404(Catalog, pk=request.POST.get('customer'),
                                    tenant=tenant, category='CUSTOMER')
        origen = CrossingTask.LA_CREO_LA_CASA

    dia = parse_date_or_none(request.POST.get('fecha_de_cruce'))
    if not dia:
        return _cruces_con_error(request, cliente.pk,
                                 _('Pick the crossing day.'))

    tarea = CrossingTask.objects.create(
        tenant=tenant, customer=cliente, fecha_de_cruce=dia, origen=origen,
        # Cuando la crea el cliente no hay nada que confirmar: la instruccion
        # es suya.
        confirmada_por_el_cliente=(origen == CrossingTask.LA_CREO_EL_CLIENTE),
        confirmada_en=(timezone.now()
                       if origen == CrossingTask.LA_CREO_EL_CLIENTE else None),
        created_by=request.user)
    if tarea.espera_confirmacion:
        notifications.en_segundo_plano(
            notifications.avisar_cruce_por_confirmar, tarea,
            triggered_by=request.user)
    return redirect(f"{reverse('cruces_panel')}?customer={cliente.pk}")


# ── Marcar y luego crear ────────────────────────────────────────────────────
#
# Lo que se diseno fue esto: el cliente ve su mercancia guardada, marca lo que
# quiere cruzar, elige el dia y crea la tarea. Lo primero que se construyo fue
# al reves -- una tarea vacia con fecha y despues los embarques de uno en uno,
# un viaje al servidor por cada uno --, que en el telefono es un suplicio.
#
# Esta pantalla es la de marcar. Sirve para las dos cosas que pasan de verdad:
# armar un cruce nuevo y añadir varios a uno que ya existe. Se llega desde la
# pantalla de cruces y desde Operaciones, en PC y en movil, con lo marcado alla
# ya marcado aqui.


def _libres_del_cliente(tenant, cliente):
    """
    Los embarques del cliente que se pueden mandar a cruce.

    Las entradas que siguen en bodega y no van ya en otra tarea viva: un
    embarque no puede ir en dos camiones.
    """
    ya_comprometidos = set(CrossingTaskItem.objects
                           .filter(task__tenant=tenant, task__customer=cliente)
                           .exclude(task__estado=CrossingTask.CANCELADA)
                           .values_list('operation_id', flat=True))
    return [op for op in WarehouseOperation.objects
            .filter(tenant=tenant, customer=cliente, operation_type='ENTRY')
            .select_related('bundle_type', 'shipper')
            .order_by('-date', '-created_at')
            if op.status != 'Released Goods' and op.pk not in ya_comprometidos]


def _desde_valido(valor, por_defecto):
    return valor if valor in dict(CrossingTaskItem.ORIGENES) else por_defecto


def _contexto_de_armar(request, cliente_pk=None, marcados=None, error=None):
    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)

    clientes = Catalog.objects.filter(
        tenant=tenant, category='CUSTOMER', active=True).order_by('name')

    # Lo que viene marcado de Operaciones. Puede traer de todo -- salidas, lo
    # ya liberado, lo que ya va en otro cruce, de varios clientes -- porque
    # alla la casilla no sabe nada de cruces. Aqui se separa lo que entra de
    # lo que no, y lo que no se dice en vez de perderlo callado.
    if marcados is None:
        crudo = request.GET.get('ops') or ''
        marcados = [int(p) for p in re.split(r'[,\s]+', crudo) if p.isdigit()]

    # Si llega con lo seleccionado en Operaciones, la pantalla es solo eso y
    # el dia: ni la lista entera del cliente, ni el selector de cliente, ni
    # las tareas abiertas. Sin seleccion sigue siendo la lista para marcar.
    solo = (request.POST.get('solo') == '1' if request.method == 'POST'
            else bool(marcados))

    if profile.is_customer():
        clientes = clientes.filter(pk=getattr(profile.customer, 'pk', None))
        cliente = clientes.first()
    else:
        pedido = cliente_pk if cliente_pk is not None else request.GET.get('customer')
        if not pedido and marcados and solo:
            # Lo marcado en Operaciones es de varios clientes: un cruce por
            # cada uno, todos el mismo dia, desde una sola pantalla.
            grupos = _grupos_por_cliente(request, tenant, marcados)
            if grupos is not None:
                return grupos
        if not pedido and marcados:
            # La casa llega desde Operaciones sin haber elegido cliente: manda
            # el del primer embarque marcado.
            pedido = (WarehouseOperation.objects
                      .filter(tenant=tenant, pk__in=marcados)
                      .exclude(customer=None)
                      .order_by('pk')
                      .values_list('customer_id', flat=True).first())
        cliente = clientes.filter(pk=pedido).first() if pedido else None

    contexto = {
        'clientes': clientes,
        'cliente': cliente,
        'es_cliente': profile.is_customer(),
        'error': error,
        'hoy': timezone.localdate(),
        'marcados_crudo': ','.join(str(p) for p in marcados),
        'solo': solo,
        'modo': request.POST.get('modo'),
        'desde': _desde_valido(request.GET.get('desde') or request.POST.get('desde'),
                               CrossingTaskItem.DESDE_LA_TAREA),
    }
    if cliente is None:
        return contexto

    libres = _libres_del_cliente(tenant, cliente)
    pks_libres = {op.pk for op in libres}
    marcados = set(marcados)
    if solo:
        libres = [op for op in libres if op.pk in marcados]
    for op in libres:
        op.marcado = op.pk in marcados
        op.bultos_pedidos = request.POST.get('bultos_%d' % op.pk, '')

    # Los marcados que no entran, con su por que.
    fuera = []
    if marcados - pks_libres:
        for op in (WarehouseOperation.objects
                   .filter(tenant=tenant, pk__in=marcados - pks_libres)
                   .select_related('customer')):
            if profile.is_customer() and op.customer_id != cliente.pk:
                continue
            if op.customer_id != cliente.pk:
                por_que = _('belongs to another customer')
            elif op.operation_type != 'ENTRY':
                por_que = _('only entries cross')
            elif op.status == 'Released Goods':
                por_que = _('already released')
            else:
                por_que = _('already in another crossing')
            fuera.append({'op': op, 'por_que': por_que})

    # Las tareas a las que todavia se les puede añadir: las abiertas y las que
    # ya tienen orden de carga -- esas con motivo, como en la propia tarea.
    abiertas = list(CrossingTask.objects
                    .filter(tenant=tenant, customer=cliente,
                            estado__in=[CrossingTask.ABIERTA,
                                        CrossingTask.CON_ORDEN])
                    .order_by('fecha_de_cruce'))
    destino = request.GET.get('tarea') or request.POST.get('tarea') or ''

    contexto.update({
        'libres': libres,
        'fuera': fuera,
        'abiertas': abiertas,
        'destino': int(destino) if destino.isdigit() else 0,
        'fecha_pedida': request.POST.get('fecha_de_cruce', ''),
        'motivo_pedido': request.POST.get('motivo', ''),
    })
    return contexto


def _grupos_por_cliente(request, tenant, marcados):
    """
    La pantalla de marcar cuando lo seleccionado en Operaciones es de varios
    clientes. Solo la casa llega aqui: el cliente solo ve lo suyo.

    Una tarea de cruce es de un cliente -- su confirmacion, su correo, su orden
    de carga --, asi que no se mezclan: sale una tarea por cliente. Lo que se
    ahorra es la vuelta: antes habia que volver a Operaciones y marcar cliente
    por cliente. Devuelve None si lo marcado es de un solo cliente, y entonces
    la pantalla sigue siendo la de siempre.
    """
    ops = list(WarehouseOperation.objects
               .filter(tenant=tenant, pk__in=marcados)
               .select_related('customer'))
    ids_clientes = {op.customer_id for op in ops if op.customer_id}
    if len(ids_clientes) < 2:
        return None

    clientes = list(Catalog.objects
                    .filter(tenant=tenant, category='CUSTOMER', pk__in=ids_clientes)
                    .order_by('name'))
    marcados = set(marcados)
    grupos = []
    for cliente in clientes:
        libres = [op for op in _libres_del_cliente(tenant, cliente)
                  if op.pk in marcados]
        for op in libres:
            op.marcado = True
            op.bultos_pedidos = request.POST.get('bultos_%d' % op.pk, '')
        if libres:
            grupos.append({'cliente': cliente, 'libres': libres})
    pks_libres = {op.pk for g in grupos for op in g['libres']}
    fuera = []
    for op in ops:
        if op.pk in pks_libres:
            continue
        if not op.customer_id:
            por_que = _('has no customer')
        elif op.operation_type != 'ENTRY':
            por_que = _('only entries cross')
        elif op.status == 'Released Goods':
            por_que = _('already released')
        else:
            por_que = _('already in another crossing')
        fuera.append({'op': op, 'por_que': por_que})

    return {
        'clientes': clientes,
        'cliente': None,
        'es_cliente': False,
        'hoy': timezone.localdate(),
        'marcados_crudo': ','.join(str(p) for p in sorted(marcados)),
        'solo': True,
        'varios': True,
        'grupos': grupos,
        'libres': [op for g in grupos for op in g['libres']],
        'fuera': fuera,
        'desde': _desde_valido(request.GET.get('desde') or request.POST.get('desde'),
                               CrossingTaskItem.DESDE_LA_TAREA),
        'fecha_pedida': request.POST.get('fecha_de_cruce', ''),
    }


class _NoEntra(Exception):
    """Un embarque marcado que no puede ir; deshace todo lo demas."""


def _meter_marcados(request, tarea, pks, libres, motivo, desde):
    """Mete en la tarea los embarques marcados, o levanta _NoEntra."""
    for pk in pks:
        op = libres.get(pk)
        if op is None:
            raise _NoEntra(_('One of the marked shipments can no longer '
                             'go: it was released or put in another '
                             'crossing meanwhile.'))
        # El candado se mira contra lo que ya va dentro, que incluye lo
        # que se acaba de meter en esta misma vuelta: dos marcados con
        # patentes distintas chocan entre ellos, no solo con la tarea.
        choca = tarea.choque_al_meter(op)
        if choca:
            raise _NoEntra(choca['mensaje'])
        try:
            cuantos = int(request.POST.get('bultos_%d' % pk) or 0)
        except (TypeError, ValueError):
            cuantos = 0
        tope = op.bundle_qty or 0
        if cuantos and tope and cuantos > tope:
            raise _NoEntra(_('%(op)s only has %(n)d bundles.')
                           % {'op': op.custom_id, 'n': tope})
        CrossingTaskItem.objects.create(
            task=tarea, operation=op, added_by=request.user,
            motivo=motivo, bultos=(cuantos or None), desde=desde)
    _versionar_orden(tarea, request.user)


# Como se reparten en tareas los embarques marcados:
#   pedimento -- una tarea por pedimento: cada uno cruza por su lado;
#   cliente   -- una tarea por cliente con todos sus pedimentos (lo de siempre);
#   camion    -- una tarea por cliente, todas en un camion compartido (TCC).
MODO_POR_PEDIMENTO, MODO_POR_CLIENTE, MODO_CAMION = 'pedimento', 'cliente', 'camion'


def _modo_de_cruce(valor, varios_clientes):
    modos = [MODO_POR_PEDIMENTO, MODO_POR_CLIENTE]
    if varios_clientes:
        modos.append(MODO_CAMION)
    return valor if valor in modos else MODO_POR_CLIENTE


def _separar_por_pedimento(pks):
    """
    Los embarques de un cliente, en grupos que cruzan juntos: los que comparten
    pedimento van en el mismo grupo; uno sin pedimento va solo.
    """
    pedimento_de = {}
    for op_id, ped_id in (PedimentoBundle.objects
                          .filter(operation_id__in=pks)
                          .order_by('pedimento_id')
                          .values_list('operation_id', 'pedimento_id')):
        pedimento_de.setdefault(op_id, ped_id)
    grupos = {}
    for pk in pks:
        clave = ('ped', pedimento_de[pk]) if pk in pedimento_de else ('op', pk)
        grupos.setdefault(clave, []).append(pk)
    return list(grupos.values())


def _armar_para_varios(request, tenant, marcados, cliente_fijo=None, de_vuelta=None):
    """
    Crear tareas nuevas, todas el mismo dia, repartidas segun el modo elegido.

    Sirve a la pantalla de varios clientes y, con `cliente_fijo`, a la de un
    cliente cuando se pide una tarea por pedimento. Todo o nada: si un embarque
    no entra, no se crea ninguna tarea ni el camion -- tres de cuatro cruces
    creados se leen como cuatro.
    """
    profile = get_profile(request.user)
    if de_vuelta is None:
        def de_vuelta(mensaje):
            contexto = _grupos_por_cliente(request, tenant, marcados) or {
                'libres': [], 'solo': True, 'es_cliente': False}
            contexto['error'] = str(mensaje)
            contexto['modo'] = request.POST.get('modo')
            return render(request, 'warehouse/cruce_armar.html', contexto, status=422)

    if not marcados:
        return de_vuelta(_('Mark at least one shipment.'))
    dia = parse_date_or_none(request.POST.get('fecha_de_cruce'))
    if not dia:
        return de_vuelta(_('Pick the crossing day.'))

    desde = _desde_valido(request.POST.get('desde'), CrossingTaskItem.DESDE_LA_TAREA)
    por_cliente = {}
    for op in WarehouseOperation.objects.filter(tenant=tenant, pk__in=marcados).order_by('pk'):
        if not op.customer_id:
            return de_vuelta(_('%(op)s has no customer.') % {'op': op.custom_id})
        por_cliente.setdefault(op.customer_id, []).append(op.pk)
    if cliente_fijo is not None:
        clientes = [cliente_fijo]
    else:
        clientes = list(Catalog.objects
                        .filter(tenant=tenant, category='CUSTOMER', pk__in=por_cliente)
                        .order_by('name'))
    if (not clientes or set(por_cliente) - {c.pk for c in clientes}
            or set(marcados) - {pk for pks in por_cliente.values() for pk in pks}):
        raise Http404

    modo = _modo_de_cruce(request.POST.get('modo'), len(clientes) > 1)
    lo_creo_el_cliente = profile.is_customer()
    origen = (CrossingTask.LA_CREO_EL_CLIENTE if lo_creo_el_cliente
              else CrossingTask.LA_CREO_LA_CASA)

    nuevas = []
    camion = None
    try:
        with transaction.atomic():
            if modo == MODO_CAMION:
                camion = Camion.objects.create(
                    tenant=tenant, fecha_de_cruce=dia, created_by=request.user)
            for cliente in clientes:
                libres = {op.pk: op for op in _libres_del_cliente(tenant, cliente)}
                pks = por_cliente[cliente.pk]
                grupos = (_separar_por_pedimento(pks) if modo == MODO_POR_PEDIMENTO
                          else [pks])
                for grupo in grupos:
                    tarea = CrossingTask.objects.create(
                        tenant=tenant, customer=cliente, fecha_de_cruce=dia,
                        origen=origen,
                        confirmada_por_el_cliente=lo_creo_el_cliente,
                        confirmada_en=timezone.now() if lo_creo_el_cliente else None,
                        camion=camion, created_by=request.user)
                    _meter_marcados(request, tarea, grupo, libres, '', desde)
                    nuevas.append(tarea)
    except _NoEntra as e:
        return de_vuelta(e)

    # Si las armo la casa, cada cliente recibe su "esto es lo que entendimos,
    # confirmalo", con lo suyo y nada de los demas.
    for tarea in nuevas:
        if tarea.espera_confirmacion:
            notifications.en_segundo_plano(
                notifications.avisar_cruce_por_confirmar, tarea,
                triggered_by=request.user)
    if camion:
        return redirect(f"{reverse('cruces_panel')}#camion-{camion.pk}")
    if cliente_fijo is not None:
        return redirect(f"{reverse('cruces_panel')}?customer={cliente_fijo.pk}"
                        f"#tarea-{nuevas[0].pk}")
    return redirect(f"{reverse('cruces_panel')}#tarea-{nuevas[0].pk}")


@login_required
def cruce_armar(request):
    """
    Marcar la mercancia y crear el cruce de un solo envio.

    O añadirla a un cruce que ya existe, si se elige uno. Todo o nada: si un
    solo embarque no entra -- el candado del agente aduanal, los bultos de
    mas -- no se crea nada y la pantalla vuelve con lo marcado intacto y el
    motivo escrito arriba. Media tarea creada es peor que ninguna: el cliente
    cree que pidio el cruce y le falta la mitad.
    """
    if request.method != 'POST':
        return render(request, 'warehouse/cruce_armar.html',
                      _contexto_de_armar(request))

    tenant  = get_tenant_or_404(request)
    profile = get_profile(request.user)
    marcados = [int(p) for p in request.POST.getlist('ops') if p.isdigit()]

    if request.POST.get('varios') == '1' and not profile.is_customer():
        return _armar_para_varios(request, tenant, marcados)

    if profile.is_customer():
        cliente = get_object_or_404(Catalog, pk=getattr(profile.customer, 'pk', None),
                                    tenant=tenant, category='CUSTOMER')
    else:
        cliente = get_object_or_404(Catalog, pk=request.POST.get('customer'),
                                    tenant=tenant, category='CUSTOMER')

    def de_vuelta(mensaje):
        return render(request, 'warehouse/cruce_armar.html',
                      _contexto_de_armar(request, cliente.pk, marcados, str(mensaje)),
                      status=422)

    if not marcados:
        return de_vuelta(_('Mark at least one shipment.'))

    desde  = _desde_valido(request.POST.get('desde'), CrossingTaskItem.DESDE_LA_TAREA)
    motivo = (request.POST.get('motivo') or '').strip()

    tarea = None
    destino = request.POST.get('tarea') or ''
    nueva_pedida = not (destino.isdigit() and int(destino))
    # Una tarea por pedimento: se reparte en varias tareas nuevas.
    if nueva_pedida and request.POST.get('modo') == MODO_POR_PEDIMENTO:
        return _armar_para_varios(request, tenant, marcados,
                                  cliente_fijo=cliente, de_vuelta=de_vuelta)
    if destino.isdigit() and int(destino):
        tarea = get_object_or_404(
            CrossingTask, pk=destino, tenant=tenant, customer=cliente,
            estado__in=[CrossingTask.ABIERTA, CrossingTask.CON_ORDEN])
        if tarea.estado != CrossingTask.ABIERTA and not motivo:
            return de_vuelta(_('The load order of %(t)s is already out: '
                               'say why these shipments go in.')
                             % {'t': tarea.custom_id})
    else:
        dia = parse_date_or_none(request.POST.get('fecha_de_cruce'))
        if not dia:
            return de_vuelta(_('Pick the crossing day.'))

    libres = {op.pk: op for op in _libres_del_cliente(tenant, cliente)}
    nueva = tarea is None
    try:
        with transaction.atomic():
            if tarea is None:
                origen = (CrossingTask.LA_CREO_EL_CLIENTE if profile.is_customer()
                          else CrossingTask.LA_CREO_LA_CASA)
                # Cuando la crea el cliente no hay nada que confirmar: la
                # instruccion es suya.
                tarea = CrossingTask.objects.create(
                    tenant=tenant, customer=cliente, fecha_de_cruce=dia,
                    origen=origen,
                    confirmada_por_el_cliente=(origen == CrossingTask.LA_CREO_EL_CLIENTE),
                    confirmada_en=(timezone.now()
                                   if origen == CrossingTask.LA_CREO_EL_CLIENTE else None),
                    created_by=request.user)
                motivo = ''

            _meter_marcados(request, tarea, marcados, libres, motivo, desde)
    except _NoEntra as e:
        return de_vuelta(e)

    # Si la armo la casa, el cliente recibe "esto es lo que entendimos,
    # confirmalo". Solo al crearla: añadir a una que ya existe no es una
    # instruccion nueva. Va despues de la transaccion para que el correo diga
    # lo que de verdad quedo guardado.
    if nueva and tarea.espera_confirmacion:
        notifications.en_segundo_plano(
            notifications.avisar_cruce_por_confirmar, tarea,
            triggered_by=request.user)

    return redirect(_url_de_tarea(tarea))


@login_required
@require_POST
def cruce_confirmar(request, pk):
    """
    El cliente confirma una tarea que la casa creo por telefono.

    Un toque, no un tramite: es la instruccion telefonica puesta por escrito, y
    convierte un "yo te dije otra cosa" en algo que se puede mirar.

    Solo el cliente: si la casa pudiera confirmar por el, la confirmacion
    dejaria de probar nada. La pantalla ya le enseñaba el boton solo a el; esto
    lo asegura tambien para quien mande el formulario a mano.
    """
    if not get_profile(request.user).is_customer():
        raise Http404
    tarea = _cruce_del_tenant(request, pk)
    if not tarea.confirmada_por_el_cliente:
        tarea.confirmada_por_el_cliente = True
        tarea.confirmada_en = timezone.now()
        tarea.save(update_fields=['confirmada_por_el_cliente', 'confirmada_en',
                                  'updated_at'])
        notifications.en_segundo_plano(
            notifications.avisar_cruce_confirmado, tarea,
            triggered_by=request.user)
    return redirect(_url_de_tarea(tarea))


@login_required
@require_POST
def cruce_meter(request, pk):
    """
    Meter un embarque en la tarea.

    Aqui salta el candado del agente aduanal, y salta temprano: una tarea con
    dos patentes no podria subirse entera a ningun camion y habria que
    partirla. Avisar al meter el embarque cuesta un mensaje; avisar al armar el
    cruce cuesta descargar un camion.
    """
    tenant = get_tenant_or_404(request)
    tarea  = _cruce_del_tenant(request, pk)

    op = get_object_or_404(WarehouseOperation, pk=request.POST.get('operation'),
                           tenant=tenant, customer=tarea.customer)

    if CrossingTaskItem.objects.filter(
            task__tenant=tenant, operation=op).exclude(
            task__estado=CrossingTask.CANCELADA).exists():
        return _cruces_con_error(
            request, tarea.customer_id,
            _('%(op)s is already in another crossing.') % {'op': op.custom_id})

    choca = tarea.choque_al_meter(op)
    if choca:
        return _cruces_con_error(request, tarea.customer_id, choca['mensaje'])

    # A partir de que hay una orden de carga emitida, meter o sacar pide
    # motivo: el camion ya se esta preparando con una lista, y cambiarla sin
    # decir por que es lo que hace que bodega y oficina dejen de cuadrar.
    motivo = (request.POST.get('motivo') or '').strip()
    if tarea.estado != CrossingTask.ABIERTA and not motivo:
        return _cruces_con_error(
            request, tarea.customer_id,
            _('The load order is already out: say why this shipment goes in.'))

    # Cuantos bultos van en este cruce. Vacio significa todos, que es el caso
    # normal; el numero se teclea para el caso de los 19 de 20.
    try:
        cuantos = int(request.POST.get('bultos') or 0)
    except (TypeError, ValueError):
        cuantos = 0
    tope = op.bundle_qty or 0
    if cuantos and tope and cuantos > tope:
        return _cruces_con_error(
            request, tarea.customer_id,
            _('%(op)s only has %(n)d bundles.') % {'op': op.custom_id, 'n': tope})

    CrossingTaskItem.objects.create(
        task=tarea, operation=op, added_by=request.user, motivo=motivo,
        bultos=(cuantos or None),
        desde=(request.POST.get('desde') or CrossingTaskItem.DESDE_LA_TAREA))
    _versionar_orden(tarea, request.user)

    volver = request.POST.get('volver')
    if volver == 'impuestos':
        return redirect(f"{reverse('impuestos_panel')}?customer={tarea.customer_id}")
    return redirect(_url_de_tarea(tarea))


@login_required
@require_POST
def cruce_sacar(request, pk):
    """
    Sacar un embarque. Vuelve a estar libre para el siguiente cruce.

    Solo la casa. Al cliente el boton le causaba confusion y un toque de mas
    le sacaba un pedimento de la tarea; si quiere sacar algo, lo pide.
    """
    if get_profile(request.user).is_customer():
        raise Http404
    tarea = _cruce_del_tenant(request, pk)
    renglon = get_object_or_404(CrossingTaskItem,
                                pk=request.POST.get('renglon'), task=tarea)
    motivo = (request.POST.get('motivo') or '').strip()
    if tarea.estado != CrossingTask.ABIERTA and not motivo:
        return _cruces_con_error(
            request, tarea.customer_id,
            _('The load order is already out: say why this shipment comes out.'))
    renglon.delete()
    if not _desaparece_si_quedo_vacia(tarea):
        _versionar_orden(tarea, request.user)
    return redirect(_url_de_tarea(tarea))


# ── Mover o quitar un pedimento ──────────────────────────────────────────────
#
# La tarea es un camion; sus renglones son pedimentos y cada pedimento lleva
# sus pedidos. Un pedimento se puede mover a otro dia -- y entonces nace una
# tarea nueva solo con el, en su fecha -- o quitar del cruce, y entonces sus
# pedidos quedan libres para otro. Si era lo ultimo que le quedaba a la tarea,
# la tarea desaparece: no tiene nada que cruzar.


def _se_puede_cambiar(tarea):
    """Mientras la mercancia no se haya cargado: despues ya va en el camion."""
    return tarea.estado in (CrossingTask.ABIERTA, CrossingTask.CON_ORDEN)


def _renglones_del_pedimento(tarea, pedimento_pk):
    return [r for r in tarea.renglones.select_related('operation')
                                      .prefetch_related('operation__renglones_de_pedimento')
            if any(e.pedimento_id == pedimento_pk
                   for e in r.operation.renglones_de_pedimento.all())]


def _desaparece_si_quedo_vacia(tarea):
    """
    Una tarea sin nada dentro no existe mas. Se marca cancelada, que es lo que
    la saca de todas las pantallas; el registro se queda en la base por si
    alguien pregunta por su numero.
    """
    if tarea.renglones.exists():
        return False
    tarea.estado = CrossingTask.CANCELADA
    tarea.save(update_fields=['estado', 'updated_at'])
    return True


def _limpiar_pedimentos(pedimentos, usuario):
    """
    Al cancelar una tarea o sacarle un pedimento, sus pedimentos pierden los
    documentos y vuelven a borrador, para que al volver a un cruce se suban
    actualizados. Los validados y pagados no se tocan; el que sigue en otra
    tarea, tampoco (lo decide `Pedimento.limpiar_al_salir_del_cruce`).
    """
    for p in pedimentos:
        p.limpiar_al_salir_del_cruce(usuario)


def _pedimento_de_la_tarea(request, tarea):
    try:
        pk = int(request.POST.get('pedimento') or 0)
    except ValueError:
        pk = 0
    renglones = _renglones_del_pedimento(tarea, pk) if pk else []
    if not renglones:
        raise Http404
    pedimento = Pedimento.objects.get(pk=pk)
    return pedimento, renglones


@login_required
@require_POST
def cruce_mover_pedimento(request, pk):
    """
    Mover un solo pedimento a otro dia. Nace una tarea nueva con el, en su
    fecha, y queda escrito de cual salio y por que.
    """
    if get_profile(request.user).is_customer():
        raise Http404
    tarea = _cruce_del_tenant(request, pk)
    pedimento, renglones = _pedimento_de_la_tarea(request, tarea)
    if not _se_puede_cambiar(tarea):
        return _cruces_con_error(
            request, tarea.customer_id,
            _('This crossing is already loaded; its pedimentos can no longer move.'))

    nuevo = parse_date_or_none(request.POST.get('fecha_de_cruce'))
    motivo = request.POST.get('motivo') or ''
    if not nuevo:
        return _cruces_con_error(request, tarea.customer_id,
                                 _('Pick the new crossing day.'))
    if motivo not in dict(CambioDeDiaDeCruce.MOTIVOS):
        return _cruces_con_error(request, tarea.customer_id,
                                 _('Say why the day is moving.'))
    if nuevo == tarea.fecha_de_cruce:
        return redirect(_url_de_tarea(tarea))

    # La tarea nueva hereda si el cliente ya habia confirmado: es la misma
    # instruccion, solo en otro dia.
    nueva = CrossingTask.objects.create(
        tenant=tarea.tenant, customer=tarea.customer, fecha_de_cruce=nuevo,
        origen=tarea.origen,
        confirmada_por_el_cliente=tarea.confirmada_por_el_cliente,
        confirmada_en=tarea.confirmada_en,
        notas=str(_('Separated from %(t)s') % {'t': tarea.custom_id}),
        created_by=request.user)
    CrossingTaskItem.objects.filter(pk__in=[r.pk for r in renglones]).update(task=nueva)
    CambioDeDiaDeCruce.objects.create(
        task=nueva, fecha_anterior=tarea.fecha_de_cruce, fecha_nueva=nuevo,
        motivo=motivo,
        detalle=str(_('Pedimento %(p)s moved out of %(t)s')
                    % {'p': pedimento.etiqueta, 't': tarea.custom_id}),
        created_by=request.user)

    if not _desaparece_si_quedo_vacia(tarea):
        _versionar_orden(tarea, request.user)
    return redirect(f"{reverse('cruces_panel')}?customer={tarea.customer_id}#tarea-{nueva.pk}")


@login_required
@require_POST
def cruce_quitar_pedimento(request, pk):
    """
    Quitar un pedimento del cruce. Sus pedidos quedan libres para programarlos
    en otro; si era el ultimo, la tarea desaparece.
    """
    if get_profile(request.user).is_customer():
        raise Http404
    tarea = _cruce_del_tenant(request, pk)
    pedimento, renglones = _pedimento_de_la_tarea(request, tarea)
    if not _se_puede_cambiar(tarea):
        return _cruces_con_error(
            request, tarea.customer_id,
            _('This crossing is already loaded; its pedimentos can no longer move.'))
    motivo = (request.POST.get('motivo') or '').strip()
    if tarea.estado != CrossingTask.ABIERTA and not motivo:
        return _cruces_con_error(
            request, tarea.customer_id,
            _('The load order is already out: say why this pedimento comes out.'))

    with transaction.atomic():
        CrossingTaskItem.objects.filter(pk__in=[r.pk for r in renglones]).delete()
        _limpiar_pedimentos([pedimento], request.user)
    if _desaparece_si_quedo_vacia(tarea):
        return redirect(_url_de_tarea(tarea))
    _versionar_orden(tarea, request.user)
    return redirect(_url_de_tarea(tarea))


# ── Sacar un pedido de un pedimento ──────────────────────────────────────────
#
# Muy raro, pero pasa, incluso con el pedimento pagado: el cliente decide que
# un pedido no cruza. Lo que se queda en bodega pasa a una entrada nueva -- el
# "-A" de la original --, libre en operaciones para otro cruce; la original se
# queda con lo que si se fue. Y el pedimento puede llevar su numero de
# rectificacion.

LBS_A_KGS = Decimal('0.45359237')


def _siguiente_sufijo(op):
    base = re.sub(r'-[A-Z]$', '', op.custom_id)
    usadas = set(WarehouseOperation.objects
                 .filter(custom_id__regex=r'^%s-[A-Z]$' % re.escape(base))
                 .values_list('custom_id', flat=True))
    for letra in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ':
        if f'{base}-{letra}' not in usadas:
            return f'{base}-{letra}'
    raise ValueError('sin letras')


def _repartir_la_hoja(hoja, nueva, valor_queda, valor_tecleado, n, total, usuario):
    """
    La hoja de impuestos, partida igual que la entrada.

    El -A nace con su propio renglon y su valor; a la original se le resta,
    asi que su estimado se recalcula solo con lo que si cruza. Lo que se
    tecleo queda escrito como cuenta -- `500+700-300` -- igual que en el resto
    de la hoja. Fletes e incrementables se reparten por bultos. El impuesto
    reportado no se toca: es la cifra que la casa le mando al cliente, y
    cambiarla es decision suya.
    """
    def parte(cifra):
        if cifra is None:
            return None
        return (cifra * n / total).quantize(Decimal('0.01'))

    if hoja is None:
        enlazar_renglon_de_impuestos(nueva, usuario, valor=valor_queda,
                                     expresion=valor_tecleado)
        return
    if valor_queda is None:
        valor_queda = parte(hoja.valor_mercancia)
        valor_tecleado = str(valor_queda) if valor_queda is not None else ''

    nuevo = enlazar_renglon_de_impuestos(nueva, usuario, valor=valor_queda,
                                         expresion=valor_tecleado)
    fletes_queda, incr_queda = parte(hoja.fletes), parte(hoja.incrementables)
    if nuevo is not None:
        nuevo.fletes = fletes_queda
        nuevo.incrementables = incr_queda
        nuevo.tasa_igi = hoja.tasa_igi
        nuevo.aplica_tmec = hoja.aplica_tmec
        nuevo.save(update_fields=['fletes', 'incrementables', 'tasa_igi',
                                  'aplica_tmec', 'updated_at'])

    campos = ['updated_by', 'updated_at']
    if hoja.valor_mercancia is not None and valor_queda is not None:
        antes = (hoja.valor_expresion or str(hoja.valor_mercancia)).strip()
        # Lo tecleado si es un numero suelto; si fue una cuenta, su resultado:
        # `500+700-100+200` diria otra cosa.
        if re.fullmatch(r'[\d.,]+', valor_tecleado or ''):
            restado = valor_tecleado.replace(',', '')
        else:
            restado = f'{valor_queda:f}'
            if '.' in restado:
                restado = restado.rstrip('0').rstrip('.')
        cuenta = f'{antes}-{restado}'
        hoja.valor_mercancia = hoja.valor_mercancia - valor_queda
        hoja.valor_expresion = cuenta if len(cuenta) <= 60 else str(hoja.valor_mercancia)
        campos += ['valor_mercancia', 'valor_expresion']
    if fletes_queda is not None:
        hoja.fletes = hoja.fletes - fletes_queda
        campos.append('fletes')
    if incr_queda is not None:
        hoja.incrementables = hoja.incrementables - incr_queda
        campos.append('incrementables')
    hoja.updated_by = usuario
    hoja.save(update_fields=campos)


def _quitar_del_po(po, pedido):
    """El campo de pedidos sin el que se fue al -A."""
    partes = [x.strip() for x in re.split(r'[,;/]', po or '') if x.strip()]
    quedan = [x for x in partes if x.upper() != pedido.strip().upper()]
    return ', '.join(quedan) if len(quedan) != len(partes) else (po or '')


@login_required
@require_POST
def cruce_sacar_pedido(request, pk):
    """
    Sacar un pedido de su pedimento: nace el -A con lo que se queda, y la
    original se queda con lo que se fue.
    """
    if get_profile(request.user).is_customer():
        raise Http404
    tarea = _cruce_del_tenant(request, pk)
    renglon = get_object_or_404(CrossingTaskItem, pk=request.POST.get('renglon'),
                                task=tarea)
    op = renglon.operation
    enlaces = list(op.renglones_de_pedimento.select_related('pedimento'))

    def error(texto):
        return _cruces_con_error(request, tarea.customer_id, texto)

    if not _se_puede_cambiar(tarea):
        return error(_('This crossing is already loaded; its pedimentos can no longer move.'))
    if not enlaces:
        return error(_('This order is not in a pedimento yet: take it out of the crossing instead.'))

    # Si la entrada tiene lista de pedidos, se elige uno de ella.
    de_la_lista = None
    if (request.POST.get('pedido_id') or '').isdigit():
        de_la_lista = op.pedidos.filter(pk=request.POST['pedido_id']).first()
    pedido = (request.POST.get('pedido') or '').strip()
    if de_la_lista and not pedido:
        pedido = de_la_lista.numero
    motivo = (request.POST.get('motivo') or '').strip()
    rectificacion = (request.POST.get('rectificacion') or '').strip()
    try:
        n = int(request.POST.get('bultos') or 0)
    except ValueError:
        n = 0
    try:
        peso = Decimal((request.POST.get('peso_lbs') or '').strip() or 'x')
    except (InvalidOperation, ValueError):
        peso = None
    if peso is not None and peso <= 0:
        peso = None
    total = op.bundle_qty or 0

    if not pedido:
        return error(_('Write which order stays in the warehouse.'))
    if not motivo:
        return error(_('Say why the order comes out of the pedimento.'))
    if n < 1 or n >= total:
        return error(_('The bundles that stay must be at least 1 and fewer than '
                       '%(total)s; if everything stays, take it out of the crossing.')
                     % {'total': total})
    if peso is not None and op.weight_lbs is not None and peso >= op.weight_lbs:
        return error(_('The weight that stays must be less than the entry weight.'))
    if renglon.bultos is not None and renglon.bultos - n < 1:
        return error(_('Fewer bundles cross than the ones you want to take out.'))

    # El valor del pedido que se queda, para que la hoja de impuestos se
    # recalcule: la original paga por lo que si cruza y el -A por lo suyo. Se
    # teclea; si no, se reparte en proporcion a los bultos.
    hoja = RenglonDeImpuestos.objects.filter(operation=op).first()
    valor_tecleado = (request.POST.get('valor_usd') or '').strip()
    try:
        valor_queda = impuestos.resolver_expresion(valor_tecleado)
    except impuestos.ExpresionInvalida:
        return error(_('The value of the order that stays is not a number.'))
    if valor_queda is not None and hoja and hoja.valor_mercancia is not None \
            and valor_queda >= hoja.valor_mercancia:
        return error(_('The value that stays must be less than the entry value '
                       '(%(v)s USD).') % {'v': hoja.valor_mercancia})
    amparados = sum(e.bultos for e in enlaces)
    if n >= amparados:
        return error(_('The pedimento covers %(n)s bundles of this entry: fewer than '
                       'that can stay. If the whole order leaves the pedimento, take '
                       'the pedimento out of the crossing instead.') % {'n': amparados})

    with transaction.atomic():
        nueva = WarehouseOperation.objects.get(pk=op.pk)
        nueva.pk = None
        nueva.id = None
        nueva.custom_id = _siguiente_sufijo(op)
        nueva.po_order = pedido
        nueva.bundle_qty = n
        nueva.weight_lbs = peso
        nueva.weight_kgs = (peso * LBS_A_KGS).quantize(Decimal('0.01')) if peso else None
        # Ya no esta en el pedimento: su numero no viaja con ella.
        nueva.pedimento = ''
        nueva.ped_aduana = nueva.ped_patente = nueva.ped_consecutivo = ''
        nueva.subdivision = WarehouseOperation.SUB2
        nueva.dividida_de = op
        nueva.created_by = request.user
        nueva.email_sent = False
        nueva.save()

        op.bundle_qty = total - n
        if peso is not None and op.weight_lbs is not None:
            op.weight_lbs = op.weight_lbs - peso
            if op.weight_kgs is not None:
                op.weight_kgs = max(op.weight_kgs - nueva.weight_kgs, Decimal('0'))
        op.subdivision = WarehouseOperation.SUB1
        if de_la_lista:
            # El pedido se va con su renglon al -A; la original se queda con
            # los demas, y su campo de pedidos se compone de ellos.
            de_la_lista.operation = nueva
            de_la_lista.orden = 0
            de_la_lista.save(update_fields=['operation', 'orden'])
            quedan = list(op.pedidos.all())
            op.po_order = (', '.join(x.numero for x in quedan)[:200] if quedan
                           else _quitar_del_po(op.po_order, pedido))
        else:
            op.po_order = _quitar_del_po(op.po_order, pedido)
        op.save()

        # El reparto del pedimento pierde esos bultos (y ese peso).
        restan = n
        for enlace in enlaces:
            quita = min(enlace.bultos, restan)
            enlace.bultos -= quita
            restan -= quita
            if peso is not None and enlace.weight_lbs is not None and quita:
                enlace.weight_lbs = max(enlace.weight_lbs - peso, Decimal('0'))
            if enlace.bultos:
                enlace.save()
            else:
                enlace.delete()
            if not restan:
                break

        if renglon.bultos is not None:
            renglon.bultos -= n
        renglon.motivo = motivo
        renglon.save(update_fields=['bultos', 'motivo'])

        if rectificacion:
            for ped in {e.pedimento for e in enlaces}:
                ped.rectificacion = rectificacion
                ped.rectificacion_en = timezone.now()
                ped.save(update_fields=['rectificacion', 'rectificacion_en', 'updated_at'])

        _repartir_la_hoja(hoja, nueva, valor_queda, valor_tecleado, n, total,
                          request.user)
        _versionar_orden(tarea, request.user)

    return redirect(f"{reverse('cruces_panel')}?customer={tarea.customer_id}&tarea={tarea.pk}&separada={nueva.pk}")




# ── El camion compartido ─────────────────────────────────────────────────────
#
# Tareas de clientes distintos que salen en la misma caja el mismo dia. Solo
# la casa lo ve y lo arma; el cliente nunca se entera.


def _candidatas_para_camion(tarea):
    """Lo que puede compartir camion con `tarea`: mismo dia, aun sin cargar."""
    return (CrossingTask.objects
            .filter(tenant=tarea.tenant, fecha_de_cruce=tarea.fecha_de_cruce,
                    estado__in=[CrossingTask.ABIERTA, CrossingTask.CON_ORDEN])
            .exclude(pk=tarea.pk)
            .exclude(camion_id__isnull=False, camion_id=tarea.camion_id)
            .select_related('customer', 'camion')
            .order_by('customer__name', 'custom_id'))


@login_required
@require_POST
def cruce_camion_juntar(request, pk):
    """Meter la tarea en el camion de otra, o en uno nuevo con las dos."""
    if get_profile(request.user).is_customer():
        raise Http404
    tarea = _cruce_del_tenant(request, pk)
    if not _se_puede_cambiar(tarea):
        return _cruces_con_error(request, tarea.customer_id,
            _('This crossing is already loaded; it can no longer change trucks.'))
    otra = get_object_or_404(_candidatas_para_camion(tarea),
                             pk=request.POST.get('otra'))
    with transaction.atomic():
        camion = otra.camion
        if camion is None:
            camion = Camion.objects.create(
                tenant=tarea.tenant, fecha_de_cruce=tarea.fecha_de_cruce,
                created_by=request.user)
            otra.camion = camion
            otra.save(update_fields=['camion', 'updated_at'])
        tarea.camion = camion
        tarea.save(update_fields=['camion', 'updated_at'])
    return redirect(_url_de_tarea(tarea))


@login_required
@require_POST
def cruce_camion_salir(request, pk):
    """Sacar la tarea de su camion. Las demas siguen juntas."""
    if get_profile(request.user).is_customer():
        raise Http404
    tarea = _cruce_del_tenant(request, pk)
    if not _se_puede_cambiar(tarea):
        return _cruces_con_error(request, tarea.customer_id,
            _('This crossing is already loaded; it can no longer change trucks.'))
    tarea.camion = None
    tarea.save(update_fields=['camion', 'updated_at'])
    return redirect(_url_de_tarea(tarea))


@login_required
@require_POST
def cruce_rojo_aduana(request, pk):
    """A la mercancia le toco rojo en la aduana. Lo marca la casa."""
    if get_profile(request.user).is_customer():
        raise Http404
    tarea = _cruce_del_tenant(request, pk)
    if not tarea.marcar_rojo_aduana(request.user):
        return _cruces_con_error(request, tarea.customer_id,
            _('%(tarea)s is not in crossing: issue its remision first.')
            % {'tarea': tarea.custom_id})
    return redirect(_url_de_tarea(tarea))


def _marcar_fase(request, pk, metodo, error):
    """Un boton del semaforo. Solo la casa; el error dice por que no se pudo."""
    if get_profile(request.user).is_customer():
        raise Http404
    tarea = _cruce_del_tenant(request, pk)
    if not getattr(tarea, metodo)(request.user):
        return _cruces_con_error(request, tarea.customer_id,
                                 error % {'tarea': tarea.custom_id})
    return redirect(_url_de_tarea(tarea))


@login_required
@require_POST
def cruce_verde(request, pk):
    """Verde en la aduana mexicana. Lo marca la casa."""
    return _marcar_fase(request, pk, 'marcar_verde',
                        _('%(tarea)s is not in crossing: issue its remision first.'))


@login_required
@require_POST
def cruce_liberado(request, pk):
    """La aduana libera lo que cayo en rojo. Solo despues del rojo."""
    return _marcar_fase(request, pk, 'marcar_liberado',
                        _('%(tarea)s can only be released after a red light.'))


@login_required
@require_POST
def cruce_inspeccion(request, pk):
    """La mercancia entra a la inspeccion de SENASICA, del lado mexicano."""
    return _marcar_fase(request, pk, 'marcar_inspeccion',
                        _('%(tarea)s goes to inspection only after green light or '
                          'release, and only if one of its orders carries it.'))


@login_required
@require_POST
def cruce_entregada(request, pk):
    """La mercancia se entrego. Lo marca la casa y la tarea termina."""
    if get_profile(request.user).is_customer():
        raise Http404
    tarea = _cruce_del_tenant(request, pk)
    if not tarea.marcar_entregada(request.user):
        return _cruces_con_error(request, tarea.customer_id,
            _('%(tarea)s cannot be delivered yet: customs has not let it go '
              '(green light or released).')
            % {'tarea': tarea.custom_id})
    return redirect(_url_de_tarea(tarea))


@login_required
@require_POST
def cruce_cambiar_dia(request, pk):
    """
    Mover el dia del cruce, con su motivo.

    Se puede cambiar y eso era lo importante: por tipo de cambio, porque quedo
    mal el transfer, porque no hay sistema en la aduana. El motivo sale de una
    lista corta, y la lista corta no es burocracia: en tres meses deja
    contestar "por que se nos mueven tanto los cruces" con numeros en vez de
    con recuerdos.
    """
    tarea = _cruce_del_tenant(request, pk)

    nuevo = parse_date_or_none(request.POST.get('fecha_de_cruce'))
    motivo = request.POST.get('motivo') or ''
    if not nuevo:
        return _cruces_con_error(request, tarea.customer_id,
                                 _('Pick the new crossing day.'))
    if motivo not in dict(CambioDeDiaDeCruce.MOTIVOS):
        return _cruces_con_error(request, tarea.customer_id,
                                 _('Say why the day is moving.'))
    if nuevo == tarea.fecha_de_cruce:
        return redirect(_url_de_tarea(tarea))

    CambioDeDiaDeCruce.objects.create(
        task=tarea, fecha_anterior=tarea.fecha_de_cruce, fecha_nueva=nuevo,
        motivo=motivo, detalle=(request.POST.get('detalle') or '').strip(),
        created_by=request.user)
    tarea.fecha_de_cruce = nuevo
    # Si iba en un camion compartido, se separa sola: el camion sigue en su
    # dia con las demas, y esta queda en el suyo.
    tarea.camion = None
    tarea.save(update_fields=['fecha_de_cruce', 'camion', 'updated_at'])
    return redirect(_url_de_tarea(tarea))


@login_required
@require_POST
def cruce_cancelar(request, pk):
    """
    Cancelar una tarea. Sus embarques vuelven a estar libres.

    No se borra: alguien pidio ese cruce y se hablo de el por su numero, asi
    que el numero tiene que seguir contestando.
    """
    profile = get_profile(request.user)
    tarea = _cruce_del_tenant(request, pk)
    a_todos = request.POST.get('volver') == 'todos' and not profile.is_customer()
    if tarea.estado not in (CrossingTask.ABIERTA, CrossingTask.CON_ORDEN):
        return _cruces_con_error(
            request, None if a_todos else tarea.customer_id,
            _('This crossing is already on its way; it cannot be cancelled.'))
    with transaction.atomic():
        tarea.estado = CrossingTask.CANCELADA
        tarea.save(update_fields=['estado', 'updated_at'])
        _limpiar_pedimentos(tarea.pedimentos, request.user)
    # Desde la lista de todos se cancela sin entrar a la tarea: se regresa ahi.
    if a_todos or not profile.is_customer():
        return redirect('cruces_panel')
    return redirect(f"{reverse('cruces_panel')}?customer={tarea.customer_id}")


@login_required
@require_POST
def cruce_camion_cancelar(request, pk):
    """
    Cancelar un camion compartido entero: todas sus tareas, o ninguna.

    Si alguna ya va cargada, no se toca nada -- cancelar medio camion desde la
    lista seria una sorpresa. Esa se saca del camion entrando a ella.
    """
    if get_profile(request.user).is_customer():
        raise Http404
    tenant = get_tenant_or_404(request)
    camion = get_object_or_404(Camion, pk=pk, tenant=tenant)
    tareas = list(camion.tareas.exclude(estado=CrossingTask.CANCELADA))
    trabadas = [t.custom_id for t in tareas
                if t.estado not in (CrossingTask.ABIERTA, CrossingTask.CON_ORDEN)]
    if trabadas:
        return _cruces_con_error(
            request, None,
            _('%(camion)s cannot be cancelled: %(tareas)s is already on its way.')
            % {'camion': camion.custom_id, 'tareas': ', '.join(trabadas)})
    with transaction.atomic():
        for t in tareas:
            t.estado = CrossingTask.CANCELADA
            t.save(update_fields=['estado', 'updated_at'])
        for t in tareas:
            _limpiar_pedimentos(t.pedimentos, request.user)
    return redirect('cruces_panel')


# ═══════════════════════════════════════════════════════════════════════════
#  LA ORDEN DE CARGA, EL ESCANEO Y LA REMISION
# ═══════════════════════════════════════════════════════════════════════════


def _pedimento_que_ampara(op):
    """
    El numero de pedimento que cubre los bultos de esta operacion.

    Se mira primero el reparto por bultos, que es de donde sale de verdad desde
    que el pedimento es una entidad, y solo despues el campo suelto de la
    operacion -- que es lo unico que tienen las capturadas antes de eso. Al
    reves, la orden de carga saldria sin pedimento en el caso normal.
    """
    enlaces = op.renglones_de_pedimento.select_related('pedimento')
    numeros = []
    for enlace in enlaces:
        numero = enlace.pedimento.numero or enlace.pedimento.etiqueta
        if numero and numero not in numeros:
            numeros.append(numero)
    if numeros:
        return ' · '.join(numeros)[:100]
    return (op.pedimento or '').strip()


def _renglones_de_la_orden(orden, task):
    """
    Copia en la orden lo que la tarea dice en este momento.

    Se copia y no se mira en vivo: la orden que alguien lleva impresa tiene que
    poder compararse contra lo que decia cuando se imprimio, no contra lo que
    dice la tarea ahora. Ese es justo el eslabon que se esta rompiendo.
    """
    for renglon in task.renglones.select_related(
            'operation', 'operation__bundle_type', 'operation__shipper',
            'operation__location'):
        op = renglon.operation
        LoadOrderItem.objects.create(
            order=orden, operation=op,
            po_order=(op.po_order or '').strip(),
            bultos=renglon.bultos_que_van,
            bundle_type=op.get_bundle_type_display_name() or '',
            weight_lbs=op.weight_lbs, weight_kgs=op.weight_kgs,
            ubicacion=(op.location.code if op.location else ''),
            pedimento=_pedimento_que_ampara(op),
            shipper=op.get_shipper_display() or '',
            invoice=(op.invoice or '').strip(),
            descripcion=(op.description or '').strip())


def emitir_orden_de_carga(task, usuario=None):
    """
    Emite la orden, o sube de version la que ya existia.

    La version anterior no se borra: alguien la tiene impresa en la mano, y el
    sistema tiene que poder contestarle que ya no vale cuando la pistolee.
    """
    ultima = task.ordenes.order_by('-version').first()
    if ultima:
        ultima.obsoleta = True
        ultima.save(update_fields=['obsoleta'])
        numero, version = ultima.custom_id, ultima.version + 1
    else:
        numero = siguiente_consecutivo(LoadOrder, LoadOrder.PREFIJO)
        version = 1

    orden = LoadOrder.objects.create(task=task, custom_id=numero,
                                     version=version, emitida_por=usuario)
    _renglones_de_la_orden(orden, task)
    if task.estado == CrossingTask.ABIERTA:
        task.estado = CrossingTask.CON_ORDEN
        task.save(update_fields=['estado', 'updated_at'])
    return orden


@login_required
@require_POST
def orden_emitir(request, pk):
    """
    El boton de la orden de carga. Atenuado hasta que los pedimentos se pagan.

    Entre que la tarea se crea y que los pedimentos se pagan pueden pasar dias,
    y en todo ese tiempo no existe ninguna orden. Es a proposito: si alguien de
    oficina pide "sacame la orden ya" -- y va a pasar --, la respuesta del
    sistema es la lista de preparacion, que es lo que esa persona necesitaba de
    verdad.
    """
    profile = get_profile(request.user)
    if profile.is_customer():
        raise Http404
    tarea = _cruce_del_tenant(request, pk)

    faltan = LoadOrder.faltantes_para_emitir(tarea)
    if faltan:
        return _cruces_con_error(
            request, tarea.customer_id,
            _('The load order cannot be issued yet — missing: %(faltan)s.')
            % {'faltan': '; '.join(str(f) for f in faltan)})

    emitir_orden_de_carga(tarea, request.user)
    return redirect(_url_de_tarea(tarea))


@login_required
def orden_vigencia(request, pk, version):
    """
    Lo que contesta el QR del pie de una hoja impresa.

    Quien va a surtir lo pistolea antes de empezar y la pantalla dice una de
    dos cosas: hoja vigente, o esta hoja esta vencida y hay una v3. El papel
    sigue sin saber nada -- pero ahora se le puede preguntar al sistema en
    cinco segundos, sin llamar a oficina.
    """
    tenant = get_tenant_or_404(request)
    orden = get_object_or_404(LoadOrder, pk=pk, task__tenant=tenant)
    vigente = orden.task.ordenes.order_by('-version').first()
    return render(request, 'warehouse/orden_vigencia.html', {
        'orden': orden,
        'version_impresa': int(version),
        'vigente': vigente,
        'esta_vigente': (not orden.obsoleta and orden.version == int(version)
                         and vigente and vigente.pk == orden.pk),
    })


@login_required
def carga_verificar(request, pk):
    """
    La pantalla de escaneo, para el telefono del que esta cargando.

    Las pistolas BT433 se comportan como un teclado: cada disparo llega como si
    alguien hubiera tecleado el codigo y pulsado Enter. Asi que esto no
    necesita camara, ni permisos, ni libreria: es una caja de texto que siempre
    tiene el foco. Quien carga la lleva colgada y dispara mientras sube el
    bulto, que es como se trabaja de verdad en un anden.
    """
    tarea = _cruce_del_tenant(request, pk)
    orden = tarea.ordenes.order_by('-version').first()
    fase = (request.GET.get('fase') or EscaneoDeBulto.CARGA).upper()
    if fase not in dict(EscaneoDeBulto.FASES):
        fase = EscaneoDeBulto.CARGA

    contexto = {
        'tarea': tarea,
        'orden': orden,
        'fase': fase,
        'es_carga': fase == EscaneoDeBulto.CARGA,
        'profile': get_profile(request.user),
        'error': request.session.pop('error_de_carga', None),
        'aviso': request.session.pop('aviso_de_carga', None),
    }
    if orden:
        contexto['cuadre'] = orden.cuadre(fase)
        # Por operacion, que es como se mira en el anden: se va tachando.
        por_operacion = []
        escaneados = set(
            (e.operation.custom_id, e.numero_de_bulto)
            for e in tarea.escaneos.filter(fase=fase).select_related('operation'))
        for renglon in orden.renglones.select_related('operation'):
            hechos = sum(1 for n in range(1, renglon.bultos + 1)
                         if (renglon.operation.custom_id, n) in escaneados)
            por_operacion.append({
                'renglon': renglon, 'hechos': hechos,
                'completo': hechos >= renglon.bultos,
            })
        contexto['por_operacion'] = por_operacion
    # Los ultimos disparos, para poder deshacer el que se colo. Pasa: se
    # pistolea el bulto de al lado.
    contexto['ultimos_escaneos'] = list(
        tarea.escaneos.filter(fase=fase).select_related('operation')
        .order_by('-created_at')[:8])
    return render(request, 'warehouse/carga.html', contexto)


@login_required
@require_POST
def carga_escanear(request, pk):
    """
    Un disparo de la pistola.

    Lo que no se reconoce se rechaza. Un codigo interpretado a medias es peor
    que uno rechazado: lo segundo se ve en el momento, lo primero aparece en la
    aduana.
    """
    tenant = get_tenant_or_404(request)
    tarea  = _cruce_del_tenant(request, pk)
    fase = (request.POST.get('fase') or EscaneoDeBulto.CARGA).upper()
    if fase not in dict(EscaneoDeBulto.FASES):
        fase = EscaneoDeBulto.CARGA
    volver = f"{reverse('carga_verificar', args=[tarea.pk])}?fase={fase}"

    custom_id, numero = bultos.leer(request.POST.get('codigo'))
    if not custom_id:
        request.session['error_de_carga'] = str(
            _('That code says nothing: %(x)s')
            % {'x': (request.POST.get('codigo') or '')[:40]})
        return redirect(volver)
    if numero is None:
        # La etiqueta vieja o el identificador tecleado a mano. Se sabe de que
        # operacion es pero no de que bulto, y aqui la diferencia es todo el
        # punto: sin numero no se puede decir cuales 19 se subieron.
        request.session['error_de_carga'] = str(
            _('%(op)s has no bundle number in that code. Scan the barcode '
              'under the QR, or type it as %(op)s-1.') % {'op': custom_id})
        return redirect(volver)

    op = WarehouseOperation.objects.filter(tenant=tenant,
                                           custom_id=custom_id).first()
    if op is None:
        request.session['error_de_carga'] = str(
            _('%(op)s is not an operation of this company.') % {'op': custom_id})
        return redirect(volver)

    orden = tarea.ordenes.order_by('-version').first()
    ya = EscaneoDeBulto.objects.filter(task=tarea, operation=op,
                                       numero_de_bulto=numero, fase=fase).first()
    if ya:
        # Repetido: no es otro bulto, es el mismo otra vez. Se dice en vez de
        # contarlo dos veces.
        request.session['aviso_de_carga'] = str(
            _('%(codigo)s was already scanned at %(hora)s.')
            % {'codigo': bultos.codigo(custom_id, numero),
               'hora': timezone.localtime(ya.created_at).strftime('%H:%M')})
        return redirect(volver)

    EscaneoDeBulto.objects.create(task=tarea, order=orden, operation=op,
                                  numero_de_bulto=numero, fase=fase,
                                  created_by=request.user)
    return redirect(volver)


@login_required
@require_POST
def carga_borrar_escaneo(request, pk):
    """Deshacer un disparo. Pasa: se pistolea el bulto de al lado."""
    tarea = _cruce_del_tenant(request, pk)
    escaneo = get_object_or_404(EscaneoDeBulto, pk=request.POST.get('escaneo'),
                                task=tarea)
    fase = escaneo.fase
    escaneo.delete()
    return redirect(f"{reverse('carga_verificar', args=[tarea.pk])}?fase={fase}")


@login_required
@require_POST
def remision_emitir(request, pk):
    """
    El papel que se le entrega al transfer.

    Solo sale cuando lo escaneado es exactamente lo que dice la orden vigente.
    Y tiene una salida de emergencia -- porque si no, el candado no sirve: lo
    que pasa siempre que un candado no tiene salida es que el embarque se va
    por fuera del sistema. Con discrepancia solo la autoriza un manager o
    superior y con motivo escrito, y la remision sale con la diferencia
    impresa en el papel que lleva el chofer.
    """
    profile = get_profile(request.user)
    if profile.is_customer():
        raise Http404
    tarea = _cruce_del_tenant(request, pk)

    orden = tarea.ordenes.order_by('-version').first()
    if orden is None:
        return _cruces_con_error(request, tarea.customer_id,
                                 _('There is no load order yet.'))
    if orden.obsoleta:
        return _cruces_con_error(
            request, tarea.customer_id,
            _('The crossing changed: check what changed against %(o)s.')
            % {'o': orden.etiqueta})

    cuadre = orden.cuadre()
    con_discrepancia = not cuadre['cuadra']
    motivo = (request.POST.get('motivo') or '').strip()

    if con_discrepancia:
        # Nunca staff, nunca sin motivo.
        if not (profile.is_manager() or profile.is_admin()
                or profile.is_superadmin()):
            return _cruces_con_error(
                request, tarea.customer_id,
                _('The scan does not match. Only a manager can let the truck '
                  'leave with a difference.'))
        if not motivo:
            return _cruces_con_error(
                request, tarea.customer_id,
                _('Write why the truck is leaving with a difference.'))

    diferencia = ''
    if con_discrepancia:
        # El cuadre ya devuelve cada linea escrita -- "ED260901-0001: faltan 2"
        # --, asi que aqui solo se juntan. Es lo que va a salir impreso en el
        # papel que lleva el chofer, y tiene que leerse de un vistazo en un
        # patio fiscal.
        partes = list(cuadre['faltan'])
        if cuadre['sobran']:
            partes.append(str(_('not on the order: %(cuales)s')
                              % {'cuales': ', '.join(cuadre['sobran'][:8])}))
        diferencia = ' · '.join(partes)

    # Que pedimentos lleva. Lo que ya va en otra remision de esta orden no se
    # puede repetir; y si el formulario no trae la eleccion, va todo lo que
    # falta, que es el caso normal de una sola remision.
    pendientes = Remision.pendientes_de(orden)
    if not pendientes:
        return _cruces_con_error(
            request, tarea.customer_id,
            _('Everything in this crossing already has its remision.'))
    if 'pedimentos_present' in request.POST:
        elegidos = set(request.POST.getlist('pedimentos'))
        lleva = [r for r in pendientes if r.pedimento in elegidos]
        if not lleva:
            return _cruces_con_error(
                request, tarea.customer_id,
                _('Pick the pedimentos that go in this remision.'))
    else:
        lleva = pendientes

    ultimo = tarea.escaneos.filter(fase=EscaneoDeBulto.CARGA).order_by(
        '-created_at').first()
    cliente = tarea.customer

    rem = Remision.objects.create(
        task=tarea, order=orden,
        custom_id=siguiente_consecutivo(Remision, Remision.PREFIJO),
        transfer_empresa=(request.POST.get('transfer_empresa') or '').strip(),
        transfer_chofer=(request.POST.get('transfer_chofer') or '').strip(),
        transfer_unidad=(request.POST.get('transfer_unidad') or '').strip(),
        sello=(request.POST.get('sello') or '').strip(),
        # Se proponen de la ficha del cliente y se pueden cambiar ese dia.
        linea_de_enlace=((request.POST.get('linea_de_enlace') or '').strip()
                         or cliente.linea_de_enlace),
        domicilio_de_enlace=((request.POST.get('domicilio_de_enlace') or '').strip()
                             or cliente.domicilio_de_enlace),
        destinatario=cliente.name,
        destinatario_rfc=cliente.rfc,
        destinatario_domicilio=(cliente.address or ''),
        con_discrepancia=con_discrepancia,
        motivo_discrepancia=motivo if con_discrepancia else '',
        diferencia=diferencia,
        autorizada_por=request.user if con_discrepancia else None,
        bultos_verificados=cuadre['verificados'],
        bultos_de_la_orden=cuadre['esperados'],
        verificada_por=(ultimo.created_by if ultimo else None),
        verificada_en=(ultimo.created_at if ultimo else None),
        emitida_por=request.user)
    rem.renglones.set(lleva)

    # El transfer de un camion compartido se teclea una vez: la primera
    # remision lo deja en el camion y las de los demas clientes lo proponen.
    camion = tarea.camion
    if camion and not camion.transfer_empresa and rem.transfer_empresa:
        camion.transfer_empresa = rem.transfer_empresa
        camion.transfer_chofer = rem.transfer_chofer
        camion.transfer_unidad = rem.transfer_unidad
        camion.sello = rem.sello
        camion.save(update_fields=['transfer_empresa', 'transfer_chofer',
                                   'transfer_unidad', 'sello'])

    if tarea.estado in (CrossingTask.ABIERTA, CrossingTask.CON_ORDEN):
        tarea.estado = CrossingTask.CARGADA
        tarea.save(update_fields=['estado', 'updated_at'])
    return redirect(_url_de_tarea(tarea))


# ── Los tres papeles ─────────────────────────────────────────────────────────

def _pdf(datos, nombre, descargar=False):
    resp = HttpResponse(datos, content_type='application/pdf')
    # `inline` y no `attachment`: esto se abre para imprimirlo, y bajar un
    # archivo para tener que abrirlo despues es un paso de mas en un anden.
    # El cliente si lo quiere guardar, y para eso esta `descargar`.
    modo = 'attachment' if descargar else 'inline'
    resp['Content-Disposition'] = f'{modo}; filename="{nombre}"'
    return resp


@login_required
@require_GET
def lista_de_preparacion_pdf(request, pk):
    """El papel con el que bodega baja y arma el embarque. Lo saca cualquiera."""
    tarea = _cruce_del_tenant(request, pk)
    return _pdf(papeles.lista_de_preparacion(tarea, request.user),
                f'preparacion-{tarea.custom_id}.pdf')


@login_required
@require_GET
def orden_de_carga_pdf(request, pk):
    """
    La orden de carga vigente, o la version que se pida.

    Se puede pedir una version anterior a proposito: cuando alguien llama con
    una hoja vieja en la mano, lo que hace falta es mirar exactamente esa hoja.
    """
    tarea = _cruce_del_tenant(request, pk)
    version = request.GET.get('v')
    orden = (tarea.ordenes.filter(version=version).first() if version
             else tarea.ordenes.order_by('-version').first())
    if orden is None:
        raise Http404('La tarea no tiene orden de carga')
    return _pdf(papeles.orden_de_carga(orden, request.user),
                f'{orden.custom_id}-v{orden.version}.pdf')


# ═══════════════════════════════════════════════════════════════════════════
#  LOS DOCUMENTOS DE ENTREGA DEL CRUCE
# ═══════════════════════════════════════════════════════════════════════════
#
# Lo que el cliente recibe al final, todo junto: pedimentos pagados, remision
# original, shipper, fotos de la carga y la remision firmada. Se suben en la
# tarea -- una vez, y no pedimento por pedimento -- y desde la tarea se
# descargan o se le mandan por correo, todos o uno por uno. La lista la arma
# `warehouse.entrega`.

# Lo que se puede subir desde la tarea, y que archivos acepta cada ranura.
EXT_DE_IMAGEN = ('.jpg', '.jpeg', '.png', '.heic', '.heif', '.webp')
SUBIBLES_DE_ENTREGA = {
    DocumentoDeEntrega.SHIPPER:          ('.pdf',),
    DocumentoDeEntrega.FOTOS_CARGA:      EXT_DE_IMAGEN,
    # La remision firmada es la foto que manda el chofer al entregar.
    DocumentoDeEntrega.REMISION_FIRMADA: EXT_DE_IMAGEN,
}


def preparar_entrega(tarea, usuario):
    """Le cuelga a `tarea` lo que pinta la caja de documentos de entrega."""
    # Los pedimentos se leen una sola vez y sirven para las dos listas.
    pedimentos = tarea.pedimentos
    tarea.archivos_de_entrega = entrega.archivos(tarea, usuario, pedimentos)
    tarea.entrega = entrega.por_grupo(tarea.archivos_de_entrega)
    tarea.pagados_faltan = entrega.pedimentos_sin_pagado(
        tarea, tarea.archivos_de_entrega, pedimentos)
    return tarea


def _volver_a_la_entrega(request, tarea, aviso=None, error=None):
    if aviso:
        request.session['aviso_de_cruces'] = str(aviso)
    if error:
        request.session['error_de_cruces'] = str(error)
    if request.POST.get('volver') == 'pagina':
        return redirect(reverse('cruce_documentos', args=[tarea.pk]))
    return redirect(_url_de_tarea(tarea, ancla='entrega'))


@login_required
@require_GET
def cruce_documentos(request, pk):
    """
    Los documentos de entrega de una tarea, en su propia pantalla.

    Es la puerta para las tareas que ya pasaron a cruces realizados, que es
    justo cuando llegan los ultimos papeles, y la que abre el correo.
    """
    tarea = _cruce_del_tenant(request, pk)
    profile = get_profile(request.user)
    preparar_entrega(tarea, request.user)
    return render(request, 'warehouse/cruce_documentos.html', {
        't': tarea,
        'cliente': tarea.customer,
        'es_cliente': profile.is_customer(),
        'en_pagina': True,
        'aviso': request.session.pop('aviso_de_cruces', None),
        'error': request.session.pop('error_de_cruces', None),
    })


@login_required
@require_POST
def cruce_entrega_subir(request, pk):
    """Subir uno o varios archivos a una ranura de la entrega. Solo la casa."""
    if get_profile(request.user).is_customer():
        raise Http404
    tarea = _cruce_del_tenant(request, pk)
    tipo = request.POST.get('tipo', '')
    if tipo not in SUBIBLES_DE_ENTREGA:
        raise Http404
    archivos = request.FILES.getlist('archivo')
    if not archivos:
        return _volver_a_la_entrega(request, tarea, error=_('Pick a file first.'))

    aceptadas = SUBIBLES_DE_ENTREGA[tipo]
    rechazados, nuevos = [], []
    for f in archivos:
        ext = os.path.splitext(f.name or '')[1].lower()
        tipo_mime = (getattr(f, 'content_type', '') or '').lower()
        # La camara del telefono a veces manda la foto sin extension.
        es_foto = (tipo != DocumentoDeEntrega.SHIPPER
                   and tipo_mime.startswith('image/'))
        if ext not in aceptadas and not es_foto:
            rechazados.append(f.name)
            continue
        nuevos.append(DocumentoDeEntrega.objects.create(
            task=tarea, tipo=tipo, file=f, original_name=f.name,
            uploaded_by=request.user))

    # La foto de la mercancia cargada es la salida de bodega: la primera hace
    # nacer la SD y se la manda al cliente con las fotos.
    aviso = None
    if tipo == DocumentoDeEntrega.FOTOS_CARGA and nuevos:
        from . import salidas
        salida = salidas.al_subir_fotos_de_carga(tarea, nuevos, request.user)
        if salida:
            aviso = (_('Exit report %(sd)s generated; it is being sent to the '
                       'customer with the photos.') % {'sd': salida.custom_id})
    # La remision firmada es la entrega: la tarea termina sola.
    if tipo == DocumentoDeEntrega.REMISION_FIRMADA and nuevos:
        if tarea.marcar_entregada_por_remision(request.user):
            aviso = _('Signed remision received: %(t)s is delivered.') % {
                't': tarea.custom_id}
    if rechazados:
        return _volver_a_la_entrega(request, tarea, aviso=aviso, error=(
            _('These files are not the right type and were not uploaded: %(n)s')
            % {'n': ', '.join(rechazados)}))
    return _volver_a_la_entrega(request, tarea, aviso=aviso)


@login_required
@require_POST
def cruce_entrega_quitar(request, pk):
    """Quitar un archivo de la entrega. Solo la casa."""
    if get_profile(request.user).is_customer():
        raise Http404
    tarea = _cruce_del_tenant(request, pk)
    doc = get_object_or_404(DocumentoDeEntrega, pk=request.POST.get('documento'),
                            task=tarea)
    doc.delete()
    return _volver_a_la_entrega(request, tarea)


@login_required
@require_GET
def cruce_entrega_archivo(request, pk):
    """
    Entrega un archivo de la entrega del cruce.

    La misma puerta que `pedimento_archivo`: hay que estar dentro, ser de la
    empresa o el cliente de la tarea, y el enlace firmado caduca en minutos.
    """
    tenant = get_tenant_or_404(request)
    doc = get_object_or_404(DocumentoDeEntrega.objects.select_related('task'),
                            pk=pk, task__tenant=tenant)
    profile = get_profile(request.user)
    if profile.is_customer() and \
       doc.task.customer_id != getattr(profile.customer, 'pk', None):
        raise Http404
    descargar = request.GET.get('download') == '1'
    nombre = doc.nombre
    firmada = url_firmada(doc.file, descargar_como=nombre if descargar else None)
    if firmada:
        respuesta = redirect(firmada)
        respuesta['Cache-Control'] = 'private, no-store'
        return respuesta
    try:
        contenido = doc.file.open('rb')
    except Exception as e:
        logger.warning('No se pudo abrir el documento de entrega %s: %s', doc.pk, e)
        raise Http404('El archivo no esta disponible')
    return FileResponse(contenido, as_attachment=descargar, filename=nombre)


@login_required
@require_POST
def cruce_entrega_zip(request, pk):
    """Los documentos de entrega elegidos -- o todos -- en un ZIP."""
    tarea = _cruce_del_tenant(request, pk)
    lista = entrega.elegidos(entrega.archivos(tarea, request.user),
                             request.POST.getlist('sel'))
    buf = BytesIO()
    metidos, usados = 0, set()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for archivo in lista:
            nombre = entrega.nombre_en_el_zip(tarea, archivo, usados)
            try:
                zf.writestr(nombre, archivo.leer())
                metidos += 1
            except Exception as e:
                logger.warning('No se pudo agregar %s al ZIP de %s: %s',
                               archivo.clave, tarea.custom_id, e)
    if not metidos:
        return _volver_a_la_entrega(request, tarea,
                                    error=_('There are no documents to download.'))
    buf.seek(0)
    resp = HttpResponse(buf.read(), content_type='application/zip')
    resp['Content-Disposition'] = (
        f'attachment; filename="{tarea.custom_id} - documentos.zip"')
    return resp


@login_required
@require_POST
def cruce_entrega_correo(request, pk):
    """
    Mandarle al cliente los documentos de entrega, a los correos de su ficha.

    Todos los marcados, o uno solo si se pulso el sobre de un archivo.
    """
    if get_profile(request.user).is_customer():
        raise Http404
    tarea = _cruce_del_tenant(request, pk)
    todos = entrega.archivos(tarea, request.user)
    solo = (request.POST.get('solo') or '').strip()
    lista = entrega.elegidos(todos, [solo] if solo else request.POST.getlist('sel'))
    if solo and not lista:
        raise Http404
    if not lista:
        return _volver_a_la_entrega(request, tarea,
                                    error=_('There are no documents to send.'))

    enviado, error, fuera = notifications.enviar_documentos_de_entrega(
        tarea, lista, triggered_by=request.user)
    if not enviado:
        if error == 'no_email':
            mensaje = (_('%(cliente)s has no email on file; add one in its customer card.')
                       % {'cliente': tarea.customer.name})
        elif error == 'nothing_fits':
            mensaje = _('The selected files are too large to send by email.')
        else:
            mensaje = _('The email could not be sent: %(e)s') % {'e': error}
        return _volver_a_la_entrega(request, tarea, error=mensaje)

    destinos = ', '.join(notifications.email_recipients(tarea.customer))
    aviso = (_('%(n)d document(s) sent to %(a)s.')
             % {'n': len(lista) - len(fuera), 'a': destinos})
    if fuera:
        aviso += ' ' + (_('Too large to attach (listed in the email): %(f)s')
                        % {'f': ', '.join(fuera)})
    return _volver_a_la_entrega(request, tarea, aviso=aviso)


@login_required
@require_GET
def remision_pdf(request, pk):
    """La remision, para el chofer."""
    tenant = get_tenant_or_404(request)
    rem = get_object_or_404(Remision, pk=pk, task__tenant=tenant)
    profile = get_profile(request.user)
    if profile.is_customer() and        rem.task.customer_id != getattr(profile.customer, 'pk', None):
        raise Http404
    return _pdf(papeles.remision(rem, request.user), f'{rem.custom_id}.pdf',
                descargar=bool(request.GET.get('descargar')))
