# Ayuda de Prospección

La ayuda se muestra en producción y reutiliza la ventana de onboarding en https://onboarding.focusbusinesslab.es/help. Usa el mismo servicio auxiliar gratuito; Python no recibe una clave nueva ni inicia otro proceso Node.

La ventana intercambia contexto únicamente con los dominios exactos de Prospección y verifica origen, ventana y empresa vigente antes de aplicar propuestas. La ayuda no obtiene datos de otras cuentas: recibe los campos permitidos de la ficha y los controles que ya muestra el portal. El contenido de la ficha no se duplica en el texto de contexto visible. Los permisos, cuotas, programación y cantidad de ejecuciones quedan fuera de sus cambios.

Aprobar rellena borradores revisables. Los campos de la ficha conservan su botón Guardar; las respuestas de la guía y las búsquedas conservan sus confirmaciones. No se envían formularios, guardan búsquedas ni inician investigaciones automáticamente. Cambiar de empresa invalida las propuestas anteriores. Los activos incluyen el identificador de compilación para evitar versiones antiguas en caché.

Verificación: pruebas de mensajes con dominio ajeno, ventana ajena, cuenta anterior y campo no editable; render del portal, navegación original y pruebas de aislamiento de la guía. La comprobación real en producción se registra en REGISTRO_CAMBIOS.md del proyecto Focus Business.
