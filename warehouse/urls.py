from django.urls import path
from . import views, cuenta, webhooks, carga_por_enlace, vistas_push, whatsapp, telegram

urlpatterns = [
    path('', views.login_view, name='login'),
    path('logout/', views.logout_view, name='logout'),
    path('dashboard/', views.dashboard, name='dashboard'),
    # Las cifras de la empresa, el primer panel de las dos pantallas.
    path('inicio/', views.inicio_panel, name='inicio_panel'),
    # Operations
    path('operations/create/', views.operation_create, name='operation_create'),
    path('operations/search/', views.operations_search, name='operations_search'),
    path('operations/free-entries/', views.free_entries, name='free_entries'),
    path('operations/exit-totals/', views.exit_entry_totals, name='exit_entry_totals'),
    path('operations/import/', views.operations_import, name='operations_import'),
    path('operations/layout/', views.operations_layout, name='operations_layout'),
    path('operations/<int:pk>/', views.operation_detail, name='operation_detail'),
    path('operations/<int:pk>/edit/', views.operation_edit, name='operation_edit'),
    # `operations/<pk>/delete/` se retiro: borraba con un POST pelado, sin
    # contrasena ni motivo, mientras la pantalla usaba delete-confirm. Con el
    # staff pudiendo borrar, esa puerta volvia decorativo el control.
    path('operations/<int:pk>/delete-confirm/', views.operation_delete_confirm, name='operation_delete_confirm'),
    path('operations/<int:pk>/pdf/', views.operation_pdf, name='operation_pdf'),
    path('operations/<int:pk>/label/', views.operation_label, name='operation_label'),
    path('operations/<int:pk>/email/', views.operation_send_email, name='operation_send_email'),
    path('operations/<int:pk>/whatsapp/', views.operation_send_whatsapp, name='operation_send_whatsapp'),
    path('operations/<int:pk>/download-all/', views.operation_download_all, name='operation_download_all'),
    # El hilo de la operacion. El GET lo pide el panel al abrirse y cada
    # refresco del polling; el POST escribe.
    # Los numeros de los avisos de la tabla, para no recargarla entera.
    path('operations/chat-badges/', views.chat_badges, name='chat_badges'),
    path('operations/aging-count/', views.resumen_de_vencidas, name='resumen_de_vencidas'),
    # La tabla acotada a lo que espera respuesta, que es a donde lleva el
    # contador global de mensajes sin leer.
    path('operations/unread/', views.operations_unread, name='operations_unread'),
    path('operations/aging/', views.operations_aging, name='operations_aging'),
    path('operations/<int:pk>/chat/', views.operation_chat, name='operation_chat'),
    path('operations/<int:pk>/chat/send/', views.operation_chat_send, name='operation_chat_send'),
    # Los archivos del expediente se sirven por aqui y no por el enlace
    # publico del bucket: la vista comprueba quien pide y entrega una URL
    # firmada de vida corta. Ver warehouse/almacen.py.
    path('documents/<int:doc_pk>/file/', views.document_file, name='document_file'),
    # NUEVA URL: Filtrar operaciones por usuario creador
    path('operations/by-user/<int:user_id>/', views.operations_by_user, name='operations_by_user'),
    # Digital
    path('digital/search/', views.digital_search, name='digital_search'),
    path('digital/<int:pk>/upload/', views.digital_upload, name='digital_upload'),
    # La pagina del boton del correo de entrada: sube la factura y los
    # documentos sin sesion, con un enlace firmado que solo vale para esa
    # entrada. Ver warehouse/carga_por_enlace.py.
    path('entrada/documentos/<str:token>/', carga_por_enlace.subir_por_enlace,
         name='subir_por_enlace'),
    path('digital/file/<int:doc_pk>/reorder/', views.digital_reorder, name='digital_reorder'),
    path('digital/file/<int:doc_pk>/delete/', views.digital_delete_file, name='digital_delete_file'),
    path('digital/delete-multiple/', views.digital_delete_multiple, name='digital_delete_multiple'),
    # Papelera y bitacora de borrados
    path('deletions/', views.deletion_log, name='deletion_log'),
    path('deletions/<int:doc_pk>/restore/', views.document_restore, name='document_restore'),
    path('deletions/<int:doc_pk>/purge/', views.document_purge, name='document_purge'),
    # Report generator
    path('reports/', views.report_generator, name='report_generator'),
    path('reports/pdf/', views.report_generator_pdf, name='report_generator_pdf'),
    path('reports/email/', views.report_generator_email, name='report_generator_email'),
    path('reports/excel/', views.report_generator_excel, name='report_generator_excel'),
    # Catalog
    path('catalog/create/', views.catalog_create, name='catalog_create'),
    path('catalog/list/', views.catalog_list, name='catalog_list'),
    path('catalog/import/', views.catalog_import, name='catalog_import'),
    path('catalog/layout/', views.catalog_layout, name='catalog_layout'),
    path('catalog/<int:pk>/edit/', views.catalog_edit, name='catalog_edit'),
    path('catalog/<int:pk>/delete/', views.catalog_delete, name='catalog_delete'),
    # Quien entra al sistema por parte de un cliente. Cuelga de la ficha del
    # cliente porque es ahi donde se nota que no tiene a nadie.
    path('catalog/<int:pk>/access/', views.customer_access, name='customer_access'),
    path('catalog/autocomplete/', views.catalog_autocomplete, name='catalog_autocomplete'),
    # Users
    # Bodegas y posiciones
    # La cuenta de quien entro: su contrasena y su correo de recuperacion.
    # No cuelga de `users/` porque esa pantalla es la de administrar a los
    # demas, y a esta llega cualquiera -- incluido el administrador de
    # plataforma, que no pertenece a ninguna empresa.
    path('cuenta/', cuenta.mi_cuenta, name='mi_cuenta'),
    # Avisos push. El service worker y el manifest van en la raiz: un service
    # worker solo atiende las paginas que cuelgan de donde vive.
    path('sw.js', vistas_push.service_worker, name='push_service_worker'),
    path('manifest.webmanifest', vistas_push.manifest, name='push_manifest'),
    path('push/suscribir/', vistas_push.suscribir, name='push_suscribir'),
    path('push/quitar/', vistas_push.quitar, name='push_quitar'),
    path('push/probar/', vistas_push.probar, name='push_probar'),

    # La recuperacion por correo, que se pide sin haber entrado.
    path('password/reset/', cuenta.PedirElEnlace.as_view(), name='password_reset'),
    path('password/reset/sent/', cuenta.EnlaceEnviado.as_view(),
         name='password_reset_done'),
    path('password/reset/<uidb64>/<token>/', cuenta.EscribirLaNueva.as_view(),
         name='password_reset_confirm'),
    path('password/reset/done/', cuenta.YaEstaCambiada.as_view(),
         name='password_reset_complete'),

    # Lo que Resend cuenta de un correo despues de aceptarlo: entregas y
    # rebotes. Lo llama Resend, no un navegador; lo protege la firma.
    path('webhooks/resend/', webhooks.resend_webhook, name='resend_webhook'),
    path('webhooks/whatsapp/', whatsapp.whatsapp_webhook, name='whatsapp_webhook'),
    # Lo que Telegram manda cuando alguien le escribe al bot de avisos.
    path('webhooks/telegram/', telegram.vista_webhook, name='telegram_webhook'),

    # Como quiere ver la pantalla cada quien.
    path('preferencias/tema/', views.cambiar_tema, name='cambiar_tema'),
    path('preferencias/idioma/', views.cambiar_idioma, name='cambiar_idioma'),
    path('preferencias/columnas/', views.cambiar_columnas, name='cambiar_columnas'),
    path('locations/', views.locations_panel, name='locations_panel'),
    path('locations/warehouse/create/', views.warehouse_create, name='warehouse_create'),
    path('locations/generate/', views.locations_generate, name='locations_generate'),
    path('locations/<int:pk>/toggle/', views.location_toggle, name='location_toggle'),

    path('users/', views.user_management, name='user_management'),
    path('platform/', views.platform_dashboard, name='platform_dashboard'),
    path('platform/tenants/', views.platform_tenant_list, name='platform_tenant_list'),
    path('platform/notifications/', views.platform_notifications, name='platform_notifications'),
    path('platform/invoices/', views.platform_invoices, name='platform_invoices'),
    path('platform/consumo/', views.platform_consumo, name='platform_consumo'),
    path('platform/invoices/<int:pk>/pdf/', views.platform_invoice_pdf, name='platform_invoice_pdf'),
    path('platform/users/', views.platform_users, name='platform_users'),
    # Debug
    path('debug/catalog/', views.debug_catalog, name='debug_catalog'),
    path('mobile/', views.mobile_dashboard, name='mobile_dashboard'),

    # Armar pedimentos. Cuelga del cliente y no de una tarea de cruce: un
    # pedimento se elabora y se manda a revision con solo la llegada y la
    # factura comercial, sin que exista ninguna tarea programada.
    path('pedimentos/', views.pedimentos_panel, name='pedimentos_panel'),
    path('pedimentos/new/', views.pedimento_create, name='pedimento_create'),
    path('pedimentos/slots/', views.pedimento_ranuras, name='pedimento_ranuras'),
    path('pedimentos/<int:pk>/number/', views.pedimento_numero, name='pedimento_numero'),
    path('pedimentos/<int:pk>/assign/', views.pedimento_asignar, name='pedimento_asignar'),
    path('pedimentos/<int:pk>/unassign/', views.pedimento_quitar, name='pedimento_quitar'),
    path('pedimentos/<int:pk>/delete/', views.pedimento_borrar, name='pedimento_borrar'),

    # Las ranuras del expediente del pedimento, que son las que deciden si el
    # boton de enviar a revision se enciende.
    path('pedimentos/<int:pk>/upload/', views.pedimento_subir, name='pedimento_subir'),
    path('pedimentos/<int:pk>/upload/remove/', views.pedimento_quitar_documento,
         name='pedimento_quitar_documento'),
    path('pedimentos/<int:pk>/serials/', views.pedimento_fotos_de_series,
         name='pedimento_fotos_de_series'),
    path('pedimentos/file/<int:pk>/', views.pedimento_archivo, name='pedimento_archivo'),
    path('pedimentos/<int:pk>/zip/', views.pedimento_zip, name='pedimento_zip'),
    path('pedimentos/<int:pk>/review/', views.pedimento_enviar_a_revision,
         name='pedimento_enviar_a_revision'),
    # Lo que sigue a la revision: contesta el cliente, valida y paga la casa.
    path('pedimentos/<int:pk>/approve/', views.pedimento_aprobar,
         name='pedimento_aprobar'),
    path('pedimentos/<int:pk>/corrections/', views.pedimento_pedir_correcciones,
         name='pedimento_pedir_correcciones'),
    path('pedimentos/<int:pk>/validated/', views.pedimento_marcar_validado,
         name='pedimento_marcar_validado'),
    path('pedimentos/<int:pk>/paid/', views.pedimento_marcar_pagado,
         name='pedimento_marcar_pagado'),
    path('pedimentos/<int:pk>/unpaid/', views.pedimento_quitar_pagado,
         name='pedimento_quitar_pagado'),
    path('pedimentos/<int:pk>/unvalidated/', views.pedimento_quitar_validado,
         name='pedimento_quitar_validado'),
    path('pedimentos/<int:pk>/reopen/', views.pedimento_reabrir,
         name='pedimento_reabrir'),
    # La factura comercial es del embarque, no del pedimento, pero se marca y
    # se sube desde esta pantalla porque es aqui donde estorba que falte.
    path('operations/<int:pk>/invoice/mark/', views.operacion_marcar_factura,
         name='operacion_marcar_factura'),
    path('operations/<int:pk>/invoice/upload/', views.operacion_subir_factura,
         name='operacion_subir_factura'),

    # La hoja de impuestos. Una por cliente, viva siempre: no se abre al llegar
    # a un paso, se mira tres veces al dia.
    path('impuestos/', views.impuestos_panel, name='impuestos_panel'),
    # La linea que se teclea, para el embarque que todavia no llega y por eso
    # no existe como operacion. Los demas entran solos al capturar la entrada.
    path('impuestos/line/', views.renglon_manual, name='renglon_manual'),
    # La hoja en papel y la hoja al correo del cliente.
    # Los embarques marcados en la pestana Operaciones.
    path('impuestos/from-operations/', views.operaciones_a_impuestos,
         name='operaciones_a_impuestos'),
    path('impuestos/pdf/', views.impuestos_pdf, name='impuestos_pdf'),
    # Los numeros del calculo que pone la casa, con la fecha desde la que valen.
    path('impuestos/parametros/', views.impuestos_parametros, name='impuestos_parametros'),
    path('impuestos/email/', views.impuestos_email, name='impuestos_email'),
    path('impuestos/<int:pk>/save/', views.renglon_guardar, name='renglon_guardar'),
    # De que se compone la cifra. Pantalla aparte, y no un desplegable dentro
    # de la hoja, porque el cliente no entra aqui: el desglose y el colchon del
    # tipo de cambio son del tenant y del agente aduanal.
    path('impuestos/<int:pk>/calculo/', views.renglon_calculo, name='renglon_calculo'),
    # Quitar un renglon de la hoja no es borrarlo: el embarque sigue donde
    # estaba y se puede volver a poner.
    path('impuestos/<int:pk>/remove/', views.renglon_quitar, name='renglon_quitar'),
    path('impuestos/<int:pk>/restore/', views.renglon_devolver, name='renglon_devolver'),
    path('impuestos/removed/', views.impuestos_quitados, name='impuestos_quitados'),

    # Las tareas de cruce: un camion, un dia, y la mercancia que va dentro.
    path('cruces/', views.cruces_panel, name='cruces_panel'),
    path('cruces/new/', views.cruce_crear, name='cruce_crear'),
    path('cruces/done/', views.cruces_realizados, name='cruces_realizados'),
    # Marcar la mercancia y crear el cruce de un solo envio, en PC y en movil.
    path('cruces/mark/', views.cruce_armar, name='cruce_armar'),
    path('cruces/<int:pk>/confirm/', views.cruce_confirmar, name='cruce_confirmar'),
    path('cruces/<int:pk>/add/', views.cruce_meter, name='cruce_meter'),
    path('cruces/<int:pk>/remove/', views.cruce_sacar, name='cruce_sacar'),
    path('cruces/<int:pk>/pedimento/move/', views.cruce_mover_pedimento,
         name='cruce_mover_pedimento'),
    path('cruces/<int:pk>/pedimento/remove/', views.cruce_quitar_pedimento,
         name='cruce_quitar_pedimento'),
    path('cruces/<int:pk>/order-out/', views.cruce_sacar_pedido,
         name='cruce_sacar_pedido'),
    path('cruces/<int:pk>/truck/join/', views.cruce_camion_juntar,
         name='cruce_camion_juntar'),
    path('cruces/<int:pk>/truck/leave/', views.cruce_camion_salir,
         name='cruce_camion_salir'),
    path('cruces/<int:pk>/day/', views.cruce_cambiar_dia, name='cruce_cambiar_dia'),
    path('cruces/<int:pk>/green-light/', views.cruce_verde, name='cruce_verde'),
    path('cruces/<int:pk>/red-light/', views.cruce_rojo_aduana, name='cruce_rojo_aduana'),
    path('cruces/<int:pk>/released/', views.cruce_liberado, name='cruce_liberado'),
    path('cruces/<int:pk>/inspection/', views.cruce_inspeccion, name='cruce_inspeccion'),
    path('cruces/<int:pk>/delivered/', views.cruce_entregada, name='cruce_entregada'),
    path('cruces/<int:pk>/cancel/', views.cruce_cancelar, name='cruce_cancelar'),
    path('cruces/truck/<int:pk>/cancel/', views.cruce_camion_cancelar,
         name='cruce_camion_cancelar'),

    # La orden de carga, el escaneo y la remision.
    path('cruces/<int:pk>/order/', views.orden_emitir, name='orden_emitir'),
    path('cruces/<int:pk>/verify/', views.carga_verificar, name='carga_verificar'),
    path('cruces/<int:pk>/verify/scan/', views.carga_escanear, name='carga_escanear'),
    path('cruces/<int:pk>/verify/undo/', views.carga_borrar_escaneo,
         name='carga_borrar_escaneo'),
    path('cruces/<int:pk>/remision/', views.remision_emitir, name='remision_emitir'),
    # Lo que contesta el QR del pie de una hoja impresa.
    path('orden/<int:pk>/v<int:version>/', views.orden_vigencia,
         name='orden_vigencia'),

    # Los tres papeles.
    path('cruces/<int:pk>/picking.pdf', views.lista_de_preparacion_pdf,
         name='lista_de_preparacion_pdf'),
    path('cruces/<int:pk>/order.pdf', views.orden_de_carga_pdf,
         name='orden_de_carga_pdf'),
    path('remision/<int:pk>.pdf', views.remision_pdf, name='remision_pdf'),
    # Los documentos de entrega del cruce: pagados, remision, shipper y fotos.
    path('cruces/<int:pk>/documents/', views.cruce_documentos, name='cruce_documentos'),
    path('cruces/<int:pk>/documents/upload/', views.cruce_entrega_subir,
         name='cruce_entrega_subir'),
    path('cruces/<int:pk>/documents/remove/', views.cruce_entrega_quitar,
         name='cruce_entrega_quitar'),
    path('cruces/<int:pk>/documents/zip/', views.cruce_entrega_zip,
         name='cruce_entrega_zip'),
    path('cruces/<int:pk>/documents/email/', views.cruce_entrega_correo,
         name='cruce_entrega_correo'),
    path('cruces/documents/file/<int:pk>/', views.cruce_entrega_archivo,
         name='cruce_entrega_archivo'),
]