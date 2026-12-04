import os
import csv
import io
from datetime import datetime, date
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, Response
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from sqlalchemy import inspect, text

app = Flask(__name__)

# Clave secreta desde variable de entorno (con respaldo para pruebas locales)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'clave_super_secreta_sewingtrack_2026')

# Base de datos: usa Aiven PostgreSQL en producción o SQLite en local
database_url = os.environ.get('DATABASE_URL', 'sqlite:///sewingtrack.db')
if database_url.startswith("postgres://"):
    database_url = database_url.replace("postgres://", "postgresql://", 1)

app.config['SQLALCHEMY_DATABASE_URI'] = database_url
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = 'login'

# ==========================================
# MODELOS DE BASE DE DATOS
# ==========================================

class Usuario(UserMixin, db.Model):
    __tablename__ = 'usuarios'
    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(100), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    rol = db.Column(db.String(20), nullable=False)  # 'dueno', 'admin', 'proveedor', 'cliente'
    puntaje_cumplimiento = db.Column(db.Float, default=92.0)

class ProyectoLote(db.Model):
    __tablename__ = 'proyectos_lotes'
    id = db.Column(db.Integer, primary_key=True)
    numero_lote_cliente = db.Column(db.Integer, default=1)
    descripcion = db.Column(db.String(200), nullable=False)
    cantidad_prendas = db.Column(db.Integer, nullable=False)
    precio_sugerido = db.Column(db.Float, nullable=True)
    fecha_tentativa = db.Column(db.Date, nullable=True)
    es_urgente = db.Column(db.Boolean, default=False)
    fecha_creacion = db.Column(db.DateTime, default=datetime.utcnow)

    admin_id = db.Column(db.Integer, db.ForeignKey('usuarios.id'))
    cliente_id = db.Column(db.Integer, db.ForeignKey('usuarios.id'))
    proveedor_asignado_id = db.Column(db.Integer, db.ForeignKey('usuarios.id'), nullable=True)
    costo_unitario_acordado = db.Column(db.Float, nullable=True)
    fecha_entrega_acordada = db.Column(db.Date, nullable=True)
    estado_actual = db.Column(db.String(30), default='Abierto')
    # Estados: 'Abierto', 'Traslado', 'Elaboracion', 'Finalizacion', 'Espera', 'Entregado'
    fecha_recoleccion = db.Column(db.Date, nullable=True)
    hora_recoleccion = db.Column(db.String(10), nullable=True)

    admin = db.relationship('Usuario', foreign_keys=[admin_id])
    cliente = db.relationship('Usuario', foreign_keys=[cliente_id])
    proveedor = db.relationship('Usuario', foreign_keys=[proveedor_asignado_id])
    postulaciones = db.relationship('Postulacion', backref='lote', lazy=True, cascade="all, delete-orphan")
    trazabilidad = db.relationship('Trazabilidad', backref='lote', lazy=True, cascade="all, delete-orphan")

class Postulacion(db.Model):
    __tablename__ = 'postulaciones'
    id = db.Column(db.Integer, primary_key=True)
    proyecto_id = db.Column(db.Integer, db.ForeignKey('proyectos_lotes.id'), nullable=False)
    proveedor_id = db.Column(db.Integer, db.ForeignKey('usuarios.id'), nullable=False)
    costo_unidad = db.Column(db.Float, nullable=False)
    fecha_entrega_propuesta = db.Column(db.Date, nullable=False)
    score_ia = db.Column(db.Float, default=0.0)
    riesgo_ia = db.Column(db.String(20), default='Bajo')

    proveedor = db.relationship('Usuario', foreign_keys=[proveedor_id])

class Trazabilidad(db.Model):
    __tablename__ = 'trazabilidad'
    id = db.Column(db.Integer, primary_key=True)
    proyecto_id = db.Column(db.Integer, db.ForeignKey('proyectos_lotes.id'), nullable=False)
    estado = db.Column(db.String(30), nullable=False)
    fecha_actualizacion = db.Column(db.DateTime, default=datetime.utcnow)
    comentario = db.Column(db.String(250))

class Notificacion(db.Model):
    __tablename__ = 'notificaciones'
    id = db.Column(db.Integer, primary_key=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey('usuarios.id'), nullable=False)
    proyecto_id = db.Column(db.Integer, db.ForeignKey('proyectos_lotes.id'), nullable=True)
    mensaje = db.Column(db.String(300), nullable=False)
    leida = db.Column(db.Boolean, default=False)
    fecha_creacion = db.Column(db.DateTime, default=datetime.utcnow)

@login_manager.user_loader
def load_user(user_id):
    return db.session.get(Usuario, int(user_id))

NOMBRES_ROLES = {
    'dueno': 'Admin Principal',
    'admin': 'Proveedor',
    'proveedor': 'Taller',
    'cliente': 'Empresa Final'
}

def etiqueta_lote(lote):
    empresa = lote.cliente.nombre if lote.cliente else 'Sin empresa'
    num = lote.numero_lote_cliente or lote.id
    return f"{empresa} · Lote #{num}"

def enviar_notificacion(usuario_id, proyecto_id, mensaje):
    if usuario_id:
        db.session.add(Notificacion(
            usuario_id=usuario_id,
            proyecto_id=proyecto_id,
            mensaje=mensaje
        ))

@app.context_processor
def inyectar_notificaciones():
    hoy_str = date.today().strftime('%Y-%m-%d')
    if current_user.is_authenticated:
        notifs = Notificacion.query.filter_by(usuario_id=current_user.id)\
            .order_by(Notificacion.fecha_creacion.desc()).limit(15).all()
        no_leidas = Notificacion.query.filter_by(usuario_id=current_user.id, leida=False).count()
        return dict(
            notificaciones=notifs,
            no_leidas=no_leidas,
            NOMBRES_ROLES=NOMBRES_ROLES,
            hoy=hoy_str
        )
    return dict(notificaciones=[], no_leidas=0, NOMBRES_ROLES=NOMBRES_ROLES, hoy=hoy_str)

# ==========================================
# MOTOR DE INTELIGENCIA ARTIFICIAL (SmartBid AI)
# ==========================================

def calcular_smartbid_ai(costo_unidad, fecha_entrega, proveedor):
    dias_restantes = (fecha_entrega - date.today()).days
    if dias_restantes <= 0:
        dias_restantes = 1

    factor_precio = max(0, 100 - (costo_unidad * 0.35))
    factor_tiempo = max(0, 100 - (dias_restantes * 2.5))
    score = round((proveedor.puntaje_cumplimiento * 0.5) + (factor_precio * 0.3) + (factor_tiempo * 0.2), 1)
    score = min(99.9, max(10.0, score))

    if score >= 80:
        riesgo = "Bajo"
    elif score >= 60:
        riesgo = "Medio"
    else:
        riesgo = "Alto"
    return score, riesgo

# ==========================================
# RUTAS DE LA APLICACIÓN
# ==========================================

@app.route('/', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))
    if request.method == 'POST':
        email = request.form.get('email')
        password = request.form.get('password')
        user = Usuario.query.filter_by(email=email).first()
        if user and check_password_hash(user.password_hash, password):
            login_user(user)
            return redirect(url_for('dashboard'))
        flash('Credenciales incorrectas. Verifica tu correo y contraseña.', 'danger')
    return render_template('login.html')

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))

@app.route('/dashboard')
@login_required
def dashboard():
    clientes = Usuario.query.filter_by(rol='cliente').all()
    filtro = request.args.get('filtro', 'todos')

    # Consulta base según el rol (Talleres y Proveedores no ven lotes ya Entregados)
    if current_user.rol == 'dueno':
        query = ProyectoLote.query
    elif current_user.rol == 'admin':
        query = ProyectoLote.query.filter(
            ProyectoLote.admin_id == current_user.id,
            ProyectoLote.estado_actual != 'Entregado'
        )
    elif current_user.rol == 'proveedor':
        query = ProyectoLote.query.filter(
            (ProyectoLote.estado_actual == 'Abierto') |
            (ProyectoLote.proveedor_asignado_id == current_user.id),
            ProyectoLote.estado_actual != 'Entregado'
        )
    else:  # Empresa Final (cliente)
        query = ProyectoLote.query.filter_by(cliente_id=current_user.id)

    # Aplicar filtro de pestaña
    if filtro == 'abiertos':
        query = query.filter(ProyectoLote.estado_actual == 'Abierto')
    elif filtro == 'proceso':
        query = query.filter(ProyectoLote.estado_actual.in_(['Traslado', 'Elaboracion', 'Finalizacion']))
    elif filtro == 'espera':
        query = query.filter(ProyectoLote.estado_actual == 'Espera')
    elif filtro == 'entregados' and current_user.rol in ['dueno', 'cliente']:
        query = query.filter(ProyectoLote.estado_actual == 'Entregado')
    elif filtro == 'todos' and current_user.rol in ['dueno', 'cliente']:
        # En "Activos / Todos" ocultamos los ya entregados para mantener el tablero limpio
        query = query.filter(ProyectoLote.estado_actual != 'Entregado')

    lotes = query.order_by(ProyectoLote.id.desc()).all()

    total_invertido = sum(
        (l.cantidad_prendas * l.costo_unitario_acordado)
        for l in ProyectoLote.query.filter(ProyectoLote.costo_unitario_acordado.isnot(None)).all()
    )

    chart_etapas = {'labels': [], 'data': []}
    chart_talleres = {'labels': [], 'data': []}

    if current_user.rol == 'dueno':
        todos_lotes = ProyectoLote.query.all()
        etapas_bd = ['Abierto', 'Traslado', 'Elaboracion', 'Finalizacion', 'Espera', 'Entregado']
        etapas_visibles = ['Abierto', 'Traslado', 'Elaboración', 'Finalización', 'Espera', 'Entregado']
        conteo_etapas = {e: 0 for e in etapas_bd}
        carga_talleres = {}

        for l in todos_lotes:
            if l.estado_actual in conteo_etapas:
                conteo_etapas[l.estado_actual] += 1
            if l.proveedor_asignado_id and l.proveedor:
                nombre_taller = l.proveedor.nombre
                carga_talleres[nombre_taller] = carga_talleres.get(nombre_taller, 0) + (l.cantidad_prendas or 0)

        chart_etapas = {
            'labels': etapas_visibles,
            'data': [conteo_etapas[e] for e in etapas_bd]
        }
        chart_talleres = {
            'labels': list(carga_talleres.keys()) if carga_talleres else ['Sin asignaciones'],
            'data': list(carga_talleres.values()) if carga_talleres else [0]
        }

    return render_template(
        'dashboard.html',
        lotes=lotes,
        clientes=clientes,
        total_invertido=total_invertido,
        filtro_actual=filtro,
        chart_etapas=chart_etapas,
        chart_talleres=chart_talleres
    )

@app.route('/crear_lote', methods=['POST'])
@login_required
def crear_lote():
    if current_user.rol not in ['admin', 'dueno']:
        return redirect(url_for('dashboard'))

    descripcion = request.form.get('descripcion', '').strip()
    es_urgente = True if request.form.get('es_urgente') else False

    try:
        cantidad = int(request.form.get('cantidad_prendas', 0))
        cliente_id = int(request.form.get('cliente_id', 0))
        precio_sugerido = float(request.form.get('precio_sugerido', 0))
        fecha_tentativa = datetime.strptime(request.form.get('fecha_tentativa', ''), '%Y-%m-%d').date()
    except (ValueError, TypeError):
        flash('Verifica que la cantidad, precio sugerido y fecha tentativa sean válidos.', 'danger')
        return redirect(url_for('dashboard'))

    if cantidad <= 0 or precio_sugerido <= 0:
        flash('La cantidad de prendas y el precio sugerido deben ser mayores a 0.', 'warning')
        return redirect(url_for('dashboard'))

    if fecha_tentativa < date.today():
        flash('La fecha tentativa de entrega no puede ser anterior a hoy.', 'warning')
        return redirect(url_for('dashboard'))

    # Calcular número consecutivo de lote para esa Empresa Final
    ultimo_num = db.session.query(db.func.max(ProyectoLote.numero_lote_cliente))\
        .filter_by(cliente_id=cliente_id).scalar() or 0

    nuevo_lote = ProyectoLote(
        numero_lote_cliente=ultimo_num + 1,
        descripcion=descripcion,
        cantidad_prendas=cantidad,
        precio_sugerido=precio_sugerido,
        fecha_tentativa=fecha_tentativa,
        cliente_id=cliente_id,
        admin_id=current_user.id,
        es_urgente=es_urgente,
        estado_actual='Abierto'
    )
    db.session.add(nuevo_lote)
    db.session.flush()  # Obtener ID y relación cliente

    # Notificar a todos los Talleres disponibles
    talleres = Usuario.query.filter_by(rol='proveedor').all()
    for t in talleres:
        enviar_notificacion(
            t.id,
            nuevo_lote.id,
            f'Nuevo lote disponible: {etiqueta_lote(nuevo_lote)} ({cantidad} uds · Sugerido: ${precio_sugerido:,.2f}/u para el {fecha_tentativa.strftime("%d/%m/%Y")}).'
        )

    db.session.commit()
    flash(f'{etiqueta_lote(nuevo_lote)} publicado exitosamente.', 'success')
    return redirect(url_for('dashboard'))

@app.route('/editar_lote/<int:lote_id>', methods=['POST'])
@login_required
def editar_lote(lote_id):
    lote = db.session.get(ProyectoLote, lote_id)
    if not lote or current_user.rol not in ['admin', 'dueno']:
        return redirect(url_for('dashboard'))

    if current_user.rol == 'admin' and lote.admin_id != current_user.id:
        flash('No tienes permiso para editar este lote.', 'danger')
        return redirect(url_for('dashboard'))

    if lote.estado_actual != 'Abierto':
        flash('Solo se pueden editar lotes que aún están Abiertos.', 'warning')
        return redirect(url_for('dashboard'))

    try:
        precio_sug = float(request.form.get('precio_sugerido', lote.precio_sugerido or 1))
        fecha_tent = datetime.strptime(request.form.get('fecha_tentativa', ''), '%Y-%m-%d').date()
    except (ValueError, TypeError):
        flash('Precio sugerido o fecha tentativa inválidos.', 'danger')
        return redirect(url_for('dashboard'))

    if fecha_tent < date.today():
        flash('La fecha tentativa no puede ser anterior a hoy.', 'warning')
        return redirect(url_for('dashboard'))

    lote.descripcion = request.form.get('descripcion', lote.descripcion).strip()
    lote.cantidad_prendas = int(request.form.get('cantidad_prendas', lote.cantidad_prendas))
    lote.cliente_id = int(request.form.get('cliente_id', lote.cliente_id))
    lote.precio_sugerido = precio_sug
    lote.fecha_tentativa = fecha_tent
    lote.es_urgente = True if request.form.get('es_urgente') else False

    db.session.commit()
    flash(f'{etiqueta_lote(lote)} actualizado correctamente.', 'success')
    return redirect(url_for('dashboard', filtro=request.args.get('filtro', 'todos')))

@app.route('/cancelar_lote/<int:lote_id>', methods=['POST'])
@login_required
def cancelar_lote(lote_id):
    lote = db.session.get(ProyectoLote, lote_id)
    if not lote or current_user.rol not in ['admin', 'dueno']:
        return redirect(url_for('dashboard'))

    if current_user.rol == 'admin' and lote.admin_id != current_user.id:
        flash('No tienes permiso para cancelar este lote.', 'danger')
        return redirect(url_for('dashboard'))

    if lote.estado_actual != 'Abierto':
        flash('No se puede cancelar un lote que ya fue asignado a un taller.', 'warning')
        return redirect(url_for('dashboard'))

    nombre_lote = etiqueta_lote(lote)
    Notificacion.query.filter_by(proyecto_id=lote.id).delete()
    db.session.delete(lote)
    db.session.commit()
    flash(f'{nombre_lote} cancelado y retirado del Marketplace.', 'info')
    return redirect(url_for('dashboard', filtro=request.args.get('filtro', 'todos')))

@app.route('/postular/<int:lote_id>', methods=['POST'])
@login_required
def postular(lote_id):
    if current_user.rol != 'proveedor':
        return redirect(url_for('dashboard'))

    lote = db.session.get(ProyectoLote, lote_id)
    if not lote or lote.estado_actual != 'Abierto':
        flash('Este lote ya no está disponible para postulaciones ni modificaciones.', 'warning')
        return redirect(url_for('dashboard'))

    aceptar_sugerida = request.form.get('aceptar_sugerida') == '1'

    if aceptar_sugerida:
        if not lote.precio_sugerido or not lote.fecha_tentativa:
            flash('Este lote no cuenta con oferta sugerida configurada.', 'warning')
            return redirect(url_for('dashboard'))
        costo = lote.precio_sugerido
        fecha_entrega = lote.fecha_tentativa
        tipo_texto = 'aceptó tu oferta sugerida'
    else:
        try:
            costo = float(request.form.get('costo_unidad', 0))
            fecha_str = request.form.get('fecha_entrega', '')
            fecha_entrega = datetime.strptime(fecha_str, '%Y-%m-%d').date()
        except (ValueError, TypeError):
            flash('Ingresa un costo numérico válido y una fecha correcta.', 'danger')
            return redirect(url_for('dashboard'))

        if costo <= 0:
            flash('El costo unitario debe ser mayor a $0.00 MXN.', 'warning')
            return redirect(url_for('dashboard'))

        if fecha_entrega < date.today():
            flash('La fecha de entrega propuesta no puede ser anterior al día de hoy.', 'warning')
            return redirect(url_for('dashboard'))
        tipo_texto = 'envió una contraoferta'

    score_ia, riesgo_ia = calcular_smartbid_ai(costo, fecha_entrega, current_user)

    # Verificar si el taller ya tiene una postulación en este lote
    postulacion_existente = Postulacion.query.filter_by(
        proyecto_id=lote_id,
        proveedor_id=current_user.id
    ).first()

    if postulacion_existente:
        postulacion_existente.costo_unidad = costo
        postulacion_existente.fecha_entrega_propuesta = fecha_entrega
        postulacion_existente.score_ia = score_ia
        postulacion_existente.riesgo_ia = riesgo_ia
        accion_notif = 'modificó su propuesta'
        msg_flash = f'Tu oferta para {etiqueta_lote(lote)} fue actualizada. Nuevo índice SmartBid AI: {score_ia}%.'
    else:
        nueva_postulacion = Postulacion(
            proyecto_id=lote_id,
            proveedor_id=current_user.id,
            costo_unidad=costo,
            fecha_entrega_propuesta=fecha_entrega,
            score_ia=score_ia,
            riesgo_ia=riesgo_ia
        )
        db.session.add(nueva_postulacion)
        accion_notif = tipo_texto
        msg_flash = f'Propuesta enviada para {etiqueta_lote(lote)}. SmartBid AI te asignó {score_ia}%.'

    # Notificar al Proveedor dueño del lote y al Admin Principal
    destinatarios = {lote.admin_id}
    for d in Usuario.query.filter_by(rol='dueno').all():
        destinatarios.add(d.id)
    for uid in destinatarios:
        enviar_notificacion(
            uid,
            lote.id,
            f'El taller {current_user.nombre} {accion_notif} en {etiqueta_lote(lote)}: ${costo:,.2f}/u para el {fecha_entrega.strftime("%d/%m/%Y")}.'
        )

    db.session.commit()
    flash(msg_flash, 'info')
    return redirect(url_for('dashboard'))

@app.route('/asignar/<int:postulacion_id>', methods=['POST'])
@login_required
def asignar(postulacion_id):
    if current_user.rol not in ['admin', 'dueno']:
        return redirect(url_for('dashboard'))

    postulacion = db.session.get(Postulacion, postulacion_id)
    if not postulacion:
        return redirect(url_for('dashboard'))

    lote = postulacion.lote
    if current_user.rol == 'admin' and lote.admin_id != current_user.id:
        flash('Solo el proveedor que publicó este lote puede asignarlo.', 'danger')
        return redirect(url_for('dashboard'))

    lote.proveedor_asignado_id = postulacion.proveedor_id
    lote.costo_unitario_acordado = postulacion.costo_unidad
    lote.fecha_entrega_acordada = postulacion.fecha_entrega_propuesta
    lote.estado_actual = 'Traslado'

    evento_inicial = Trazabilidad(
        proyecto_id=lote.id,
        estado='Traslado',
        comentario=f'Lote asignado a {postulacion.proveedor.nombre} por {current_user.nombre}. Iniciando traslado de insumos al taller.'
    )
    db.session.add(evento_inicial)

    # Notificar al Taller asignado y a la Empresa Final
    enviar_notificacion(
        lote.proveedor_asignado_id,
        lote.id,
        f'¡Lote asignado! {etiqueta_lote(lote)} está en Traslado hacia tu taller. Confirma su llegada para iniciar Elaboración.'
    )
    enviar_notificacion(
        lote.cliente_id,
        lote.id,
        f'{etiqueta_lote(lote)} fue asignado al taller {postulacion.proveedor.nombre} y se encuentra en etapa de Traslado.'
    )

    db.session.commit()
    flash(f'{etiqueta_lote(lote)} asignado a {postulacion.proveedor.nombre}. Etapa actual: Traslado.', 'success')
    return redirect(url_for('dashboard'))

@app.route('/avanzar_estado/<int:lote_id>', methods=['POST'])
@login_required
def avanzar_estado(lote_id):
    lote = db.session.get(ProyectoLote, lote_id)
    if not lote:
        return redirect(url_for('dashboard'))

    # Control estricto por perfil:
    # - Traslado -> Elaboracion: SOLO el Taller asignado (o Admin Principal)
    # - Elaboracion -> Finalizacion: SOLO el Taller asignado (o Admin Principal)
    if lote.estado_actual not in ['Traslado', 'Elaboracion']:
        flash('Esta etapa requiere una acción específica del Proveedor o Empresa Final.', 'warning')
        return redirect(url_for('dashboard', filtro=request.args.get('filtro', 'todos')))

    if current_user.rol == 'proveedor':
        if lote.proveedor_asignado_id != current_user.id:
            flash('No tienes permiso para modificar este lote.', 'danger')
            return redirect(url_for('dashboard'))
    elif current_user.rol != 'dueno':
        flash('Solo el Taller asignado puede avanzar de Traslado a Elaboración y de Elaboración a Finalización.', 'warning')
        return redirect(url_for('dashboard'))

    nuevo_estado = 'Elaboracion' if lote.estado_actual == 'Traslado' else 'Finalizacion'
    nota_usuario = request.form.get('comentario', '').strip()

    if nuevo_estado == 'Elaboracion':
        comentario_default = f'Insumos recibidos por el taller {current_user.nombre}. Iniciando fase de Elaboración.'
        msg_notif = f'{etiqueta_lote(lote)} llegó al taller {lote.proveedor.nombre} e inició su Elaboración.'
    else:
        comentario_default = f'Producción concluida por el taller {current_user.nombre}. Lote en Finalización listo para agendar recolección.'
        msg_notif = f'{etiqueta_lote(lote)} avanzó a Finalización en {lote.proveedor.nombre}. El proveedor ya puede agendar el día de recolección.'

    lote.estado_actual = nuevo_estado
    db.session.add(Trazabilidad(
        proyecto_id=lote.id,
        estado=nuevo_estado,
        comentario=nota_usuario if nota_usuario else comentario_default
    ))

    # Notificar al Proveedor del lote, a la Empresa Final y al Admin Principal
    destinatarios = {lote.admin_id, lote.cliente_id}
    for d in Usuario.query.filter_by(rol='dueno').all():
        destinatarios.add(d.id)
    destinatarios.discard(current_user.id)

    for uid in destinatarios:
        enviar_notificacion(uid, lote.id, msg_notif)

    db.session.commit()
    flash(f'{etiqueta_lote(lote)} avanzó a la etapa: {nuevo_estado}.', 'primary')
    return redirect(url_for('dashboard', filtro=request.args.get('filtro', 'todos')))

@app.route('/agendar_recoleccion/<int:lote_id>', methods=['POST'])
@login_required
def agendar_recoleccion(lote_id):
    lote = db.session.get(ProyectoLote, lote_id)
    if not lote or lote.estado_actual not in ['Finalizacion', 'Espera']:
        return redirect(url_for('dashboard'))

    # Solo el Proveedor del lote (o Admin Principal) agenda recolección para pasar a Espera
    if current_user.rol == 'admin' and lote.admin_id != current_user.id:
        flash('Solo el proveedor asignado a este lote puede agendar la recolección.', 'danger')
        return redirect(url_for('dashboard'))
    if current_user.rol not in ['admin', 'dueno']:
        flash('Solo el Proveedor puede agendar la recolección del lote.', 'warning')
        return redirect(url_for('dashboard'))

    fecha_str = request.form.get('fecha_recoleccion')
    hora_str = request.form.get('hora_recoleccion')

    if fecha_str and hora_str:
        try:
            fecha_cita = datetime.strptime(fecha_str, '%Y-%m-%d').date()
        except ValueError:
            flash('Formato de fecha inválido.', 'danger')
            return redirect(url_for('dashboard', filtro=request.args.get('filtro', 'todos')))

        if fecha_cita < date.today():
            flash('La fecha de recolección no puede ser anterior a hoy.', 'warning')
            return redirect(url_for('dashboard', filtro=request.args.get('filtro', 'todos')))

        estaba_en_finalizacion = (lote.estado_actual == 'Finalizacion')
        lote.fecha_recoleccion = fecha_cita
        lote.hora_recoleccion = hora_str
        lote.estado_actual = 'Espera'

        accion_txt = 'Recolección agendada y lote pasado a Espera' if estaba_en_finalizacion else 'Cita de recolección actualizada'
        db.session.add(Trazabilidad(
            proyecto_id=lote.id,
            estado='Espera',
            comentario=f'{accion_txt} por {current_user.nombre} para el {fecha_cita.strftime("%d/%m/%Y")} a las {hora_str} hrs.'
        ))

        # Notificar al Taller y a la Empresa Final
        enviar_notificacion(
            lote.proveedor_asignado_id,
            lote.id,
            f'Recolección agendada para {etiqueta_lote(lote)} el {fecha_cita.strftime("%d/%m/%Y")} a las {hora_str} hrs.'
        )
        enviar_notificacion(
            lote.cliente_id,
            lote.id,
            f'{etiqueta_lote(lote)} pasó a Espera con recolección programada el {fecha_cita.strftime("%d/%m/%Y")} a las {hora_str} hrs. Cuando lo recibas, confirma la recepción.'
        )

        db.session.commit()
        flash(f'Recolección de {etiqueta_lote(lote)} agendada para el {fecha_cita.strftime("%d/%m/%Y")} a las {hora_str}.', 'success')

    return redirect(url_for('dashboard', filtro=request.args.get('filtro', 'todos')))

@app.route('/confirmar_recepcion/<int:lote_id>', methods=['POST'])
@login_required
def confirmar_recepcion(lote_id):
    lote = db.session.get(ProyectoLote, lote_id)
    if not lote or lote.estado_actual != 'Espera':
        return redirect(url_for('dashboard'))

    # Solo la Empresa Final dueña del lote (o Admin Principal) confirma recepción
    if current_user.rol == 'cliente' and lote.cliente_id != current_user.id:
        flash('No tienes permiso para confirmar este lote.', 'danger')
        return redirect(url_for('dashboard'))
    if current_user.rol not in ['cliente', 'dueno']:
        flash('Solo la Empresa Final puede dar por recibido el lote.', 'warning')
        return redirect(url_for('dashboard'))

    lote.estado_actual = 'Entregado'
    db.session.add(Trazabilidad(
        proyecto_id=lote.id,
        estado='Entregado',
        comentario=f'Recepción confirmada por {current_user.nombre} (Empresa Final). Lote concluido y archivado.'
    ))

    # Notificar al Proveedor, al Taller y al Admin Principal
    destinatarios = {lote.admin_id, lote.proveedor_asignado_id}
    for d in Usuario.query.filter_by(rol='dueno').all():
        destinatarios.add(d.id)
    destinatarios.discard(current_user.id)

    for uid in destinatarios:
        enviar_notificacion(
            uid,
            lote.id,
            f'¡Lote completado! {current_user.nombre} confirmó la recepción de {etiqueta_lote(lote)}.'
        )

    db.session.commit()
    flash(f'Has confirmado la recepción de {etiqueta_lote(lote)}. El proyecto quedó finalizado.', 'success')
    return redirect(url_for('dashboard', filtro=request.args.get('filtro', 'todos')))

@app.route('/comentar_lote/<int:lote_id>', methods=['POST'])
@login_required
def comentar_lote(lote_id):
    lote = db.session.get(ProyectoLote, lote_id)
    if not lote or current_user.rol != 'cliente' or lote.cliente_id != current_user.id:
        return redirect(url_for('dashboard'))

    texto = request.form.get('comentario_cliente', '').strip()
    if texto:
        db.session.add(Trazabilidad(
            proyecto_id=lote.id,
            estado=lote.estado_actual,
            comentario=f'Comentario de {current_user.nombre} (Empresa Final): "{texto}"'
        ))
        enviar_notificacion(
            lote.proveedor_asignado_id,
            lote.id,
            f'Nuevo comentario de {current_user.nombre} en {etiqueta_lote(lote)}: "{texto}"'
        )
        enviar_notificacion(
            lote.admin_id,
            lote.id,
            f'Comentario de {current_user.nombre} en {etiqueta_lote(lote)}: "{texto}"'
        )
        db.session.commit()
        flash('Tu comentario fue enviado al taller y registrado en la bitácora.', 'success')

    return redirect(url_for('dashboard', filtro=request.args.get('filtro', 'todos')))

@app.route('/notificaciones/leer', methods=['POST'])
@login_required
def marcar_notificaciones_leidas():
    Notificacion.query.filter_by(usuario_id=current_user.id, leida=False).update({'leida': True})
    db.session.commit()
    return redirect(request.referrer or url_for('dashboard'))

# ==========================================
# GESTIÓN Y REGISTRO DE USUARIOS (ADMIN / DUEÑO)
# ==========================================

@app.route('/usuarios', methods=['GET', 'POST'])
@login_required
def gestionar_usuarios():
    if current_user.rol not in ['admin', 'dueno']:
        flash('No tienes permisos para acceder a la gestión de usuarios.', 'danger')
        return redirect(url_for('dashboard'))

    if request.method == 'POST':
        nombre = request.form.get('nombre', '').strip()
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')
        rol = request.form.get('rol')
        puntaje_raw = request.form.get('puntaje_cumplimiento', '90')

        if Usuario.query.filter_by(email=email).first():
            flash('Ya existe un usuario registrado con ese correo electrónico.', 'warning')
            return redirect(url_for('gestionar_usuarios'))

        try:
            puntaje = float(puntaje_raw) if rol == 'proveedor' else 100.0
            puntaje = min(100.0, max(0.0, puntaje))
        except ValueError:
            puntaje = 90.0

        nuevo_usuario = Usuario(
            nombre=nombre,
            email=email,
            password_hash=generate_password_hash(password),
            rol=rol,
            puntaje_cumplimiento=puntaje
        )
        db.session.add(nuevo_usuario)
        db.session.commit()
        flash(f'Usuario "{nombre}" registrado exitosamente como {NOMBRES_ROLES.get(rol, rol)}.', 'success')
        return redirect(url_for('gestionar_usuarios'))

    usuarios = Usuario.query.order_by(Usuario.rol.asc(), Usuario.nombre.asc()).all()
    return render_template('usuarios.html', usuarios=usuarios)

@app.route('/usuarios/eliminar/<int:user_id>', methods=['POST'])
@login_required
def eliminar_usuario(user_id):
    if current_user.rol not in ['admin', 'dueno']:
        return redirect(url_for('dashboard'))

    if user_id == current_user.id:
        flash('No puedes eliminar tu propia cuenta activa.', 'warning')
        return redirect(url_for('gestionar_usuarios'))

    usuario = db.session.get(Usuario, user_id)
    if usuario:
        tiene_lotes = ProyectoLote.query.filter(
            (ProyectoLote.cliente_id == user_id) | (ProyectoLote.proveedor_asignado_id == user_id)
        ).first()
        tiene_postulaciones = Postulacion.query.filter_by(proveedor_id=user_id).first()

        if tiene_lotes or tiene_postulaciones:
            flash(f'No se puede eliminar a "{usuario.nombre}" porque tiene lotes o postulaciones vinculadas.', 'danger')
        else:
            db.session.delete(usuario)
            db.session.commit()
            flash(f'Usuario "{usuario.nombre}" eliminado correctamente.', 'info')

    return redirect(url_for('gestionar_usuarios'))

# ==========================================
# EXPORTACIÓN DE REPORTES CSV / EXCEL (ADMIN PRINCIPAL)
# ==========================================

@app.route('/exportar_reporte')
@login_required
def exportar_reporte():
    if current_user.rol != 'dueno':
        flash('Solo el Admin Principal puede descargar reportes financieros.', 'danger')
        return redirect(url_for('dashboard'))

    lotes = ProyectoLote.query.order_by(ProyectoLote.id.desc()).all()
    output = io.StringIO()
    output.write('\ufeff')
    writer = csv.writer(output)

    writer.writerow([
        'Empresa Final',
        'No. Lote Empresa',
        'Descripción',
        'Taller Asignado',
        'Cantidad Prendas',
        'Costo Unitario (MXN)',
        'Total Lote (MXN)',
        'Prioridad',
        'Estado Actual',
        'Fecha Creación',
        'Fecha Entrega Acordada'
    ])

    total_prendas_global = 0
    total_invertido_global = 0.0

    for l in lotes:
        cliente_nombre = l.cliente.nombre if l.cliente else 'Sin asignar'
        proveedor_nombre = l.proveedor.nombre if l.proveedor else 'Sin asignar'
        costo_unit = l.costo_unitario_acordado if l.costo_unitario_acordado is not None else 0.0
        total_lote = l.cantidad_prendas * costo_unit
        prioridad = 'Urgente' if l.es_urgente else 'Normal'
        fecha_crea = l.fecha_creacion.strftime('%d/%m/%Y') if l.fecha_creacion else ''
        fecha_ent = l.fecha_entrega_acordada.strftime('%d/%m/%Y') if l.fecha_entrega_acordada else 'Pendiente'

        total_prendas_global += l.cantidad_prendas
        total_invertido_global += total_lote

        writer.writerow([
            cliente_nombre,
            l.numero_lote_cliente or l.id,
            l.descripcion,
            proveedor_nombre,
            l.cantidad_prendas,
            f"{costo_unit:.2f}",
            f"{total_lote:.2f}",
            prioridad,
            l.estado_actual,
            fecha_crea,
            fecha_ent
        ])

    writer.writerow([])
    writer.writerow(['TOTALES', '', '', '', total_prendas_global, '', f"{total_invertido_global:.2f}", '', '', '', ''])

    nombre_archivo = f"reporte_sewingtrack_{date.today().strftime('%Y%m%d')}.csv"
    return Response(
        output.getvalue(),
        mimetype='text/csv; charset=utf-8-sig',
        headers={'Content-Disposition': f'attachment; filename={nombre_archivo}'}
    )

# ==========================================
# ENDPOINT DE ASISTENTE VIRTUAL (SewingBot IA)
# ==========================================

@app.route('/api/sewingbot', methods=['POST'])
@login_required
def sewingbot():
    if current_user.rol == 'cliente':
        lotes = ProyectoLote.query.filter_by(cliente_id=current_user.id).all()
    elif current_user.rol == 'admin':
        lotes = ProyectoLote.query.filter(ProyectoLote.admin_id == current_user.id, ProyectoLote.estado_actual != 'Entregado').all()
    elif current_user.rol == 'proveedor':
        lotes = ProyectoLote.query.filter(
            (ProyectoLote.estado_actual == 'Abierto') | (ProyectoLote.proveedor_asignado_id == current_user.id),
            ProyectoLote.estado_actual != 'Entregado'
        ).all()
    else:
        lotes = ProyectoLote.query.all()

    if not lotes:
        return jsonify({'respuesta': 'Actualmente no tienes lotes activos en el sistema.'})

    resumen = []
    for l in lotes:
        entrega = l.fecha_entrega_acordada.strftime('%d/%m/%Y') if l.fecha_entrega_acordada else 'Pendiente de asignar'
        resumen.append(f"• {etiqueta_lote(l)} ({l.descripcion}): etapa [{l.estado_actual}], entrega estimada: {entrega}.")

    respuesta = (
        f"Hola <strong>{current_user.nombre}</strong>, consulté la base de datos en tiempo real y este es el estado actual:<br>"
        + "<br>".join(resumen)
    )
    return jsonify({'respuesta': respuesta})

# ==========================================
# MIGRACIÓN AUTOMÁTICA E INICIALIZACIÓN (SEED)
# ==========================================

def migrar_columnas_faltantes():
    inspector = inspect(db.engine)
    if 'proyectos_lotes' in inspector.get_table_names():
        columnas = [c['name'] for c in inspector.get_columns('proyectos_lotes')]
        with db.engine.begin() as conn:
            if 'numero_lote_cliente' not in columnas:
                conn.execute(text('ALTER TABLE proyectos_lotes ADD COLUMN numero_lote_cliente INTEGER DEFAULT 1'))
            if 'precio_sugerido' not in columnas:
                conn.execute(text('ALTER TABLE proyectos_lotes ADD COLUMN precio_sugerido FLOAT'))
            if 'fecha_tentativa' not in columnas:
                conn.execute(text('ALTER TABLE proyectos_lotes ADD COLUMN fecha_tentativa DATE'))

def inicializar_datos():
    with app.app_context():
        db.create_all()
        migrar_columnas_faltantes()
        if not Usuario.query.first():
            usuarios_demo = [
                Usuario(nombre='Admin Principal', email='dueno@taller.com', password_hash=generate_password_hash('1234'), rol='dueno'),
                Usuario(nombre='Proveedor Operativo', email='admin@taller.com', password_hash=generate_password_hash('1234'), rol='admin'),
                Usuario(nombre='Maquilas del Norte', email='prov1@taller.com', password_hash=generate_password_hash('1234'), rol='proveedor', puntaje_cumplimiento=96.0),
                Usuario(nombre='Costuras Express', email='prov2@taller.com', password_hash=generate_password_hash('1234'), rol='proveedor', puntaje_cumplimiento=78.0),
                Usuario(nombre='Minera Durango S.A.', email='cliente@minera.com', password_hash=generate_password_hash('1234'), rol='cliente')
            ]
            db.session.add_all(usuarios_demo)
            db.session.commit()

            lote1 = ProyectoLote(
                numero_lote_cliente=1,
                descripcion='Lote de 200 Camisas Polo Bordadas',
                cantidad_prendas=200,
                precio_sugerido=85.0,
                fecha_tentativa=date(2026, 12, 20),
                es_urgente=False,
                admin_id=2,
                cliente_id=5,
                estado_actual='Abierto'
            )
            lote2 = ProyectoLote(
                numero_lote_cliente=2,
                descripcion='Lote de 100 Overoles de Minería con Reflejante',
                cantidad_prendas=100,
                precio_sugerido=190.0,
                fecha_tentativa=date(2026, 12, 25),
                es_urgente=True,
                admin_id=2,
                cliente_id=5,
                proveedor_asignado_id=3,
                costo_unitario_acordado=185.0,
                fecha_entrega_acordada=date(2026, 12, 25),
                estado_actual='Elaboracion'
            )
            db.session.add_all([lote1, lote2])
            db.session.commit()

            p1 = Postulacion(proyecto_id=1, proveedor_id=3, costo_unidad=85.0, fecha_entrega_propuesta=date(2026, 12, 20), score_ia=91.4, riesgo_ia='Bajo')
            p2 = Postulacion(proyecto_id=1, proveedor_id=4, costo_unidad=79.0, fecha_entrega_propuesta=date(2026, 12, 28), score_ia=74.2, riesgo_ia='Medio')
            t1 = Trazabilidad(proyecto_id=2, estado='Traslado', comentario='Tela gabardina y cintas reflectivas entregadas al taller.')
            t2 = Trazabilidad(proyecto_id=2, estado='Elaboracion', comentario='Corte y confección iniciados en taller Maquilas del Norte.')

            db.session.add_all([p1, p2, t1, t2])
            db.session.commit()

with app.app_context():
    inicializar_datos()

if __name__ == '__main__':
    app.run(debug=True)