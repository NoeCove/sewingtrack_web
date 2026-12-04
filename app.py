import os
import csv
import io
from datetime import datetime, date
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, Response
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from werkzeug.security import generate_password_hash, check_password_hash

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
    puntaje_cumplimiento = db.Column(db.Float, default=92.0)  # Histórico para SmartBid AI

class ProyectoLote(db.Model):
    __tablename__ = 'proyectos_lotes'
    id = db.Column(db.Integer, primary_key=True)
    descripcion = db.Column(db.String(200), nullable=False)
    cantidad_prendas = db.Column(db.Integer, nullable=False)
    es_urgente = db.Column(db.Boolean, default=False)
    fecha_creacion = db.Column(db.DateTime, default=datetime.utcnow)
    
    admin_id = db.Column(db.Integer, db.ForeignKey('usuarios.id'))
    cliente_id = db.Column(db.Integer, db.ForeignKey('usuarios.id'))
    proveedor_asignado_id = db.Column(db.Integer, db.ForeignKey('usuarios.id'), nullable=True)
    costo_unitario_acordado = db.Column(db.Float, nullable=True)
    fecha_entrega_acordada = db.Column(db.Date, nullable=True)
    estado_actual = db.Column(db.String(30), default='Abierto') 
    # Estados: 'Abierto', 'Traslado', 'Elaboracion', 'Finalizacion', 'Espera'
    fecha_recoleccion = db.Column(db.Date, nullable=True)
    hora_recoleccion = db.Column(db.String(10), nullable=True)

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
    estado = db.Column(db.String(30), nullable=False)  # Traslado, Elaboracion, Finalizacion, Espera
    fecha_actualizacion = db.Column(db.DateTime, default=datetime.utcnow)
    comentario = db.Column(db.String(200))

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

@app.context_processor
def inyectar_notificaciones():
    if current_user.is_authenticated:
        notifs = Notificacion.query.filter_by(usuario_id=current_user.id)\
            .order_by(Notificacion.fecha_creacion.desc()).limit(10).all()
        no_leidas = Notificacion.query.filter_by(usuario_id=current_user.id, leida=False).count()
        return dict(notificaciones=notifs, no_leidas=no_leidas, NOMBRES_ROLES=NOMBRES_ROLES)
    return dict(notificaciones=[], no_leidas=0, NOMBRES_ROLES=NOMBRES_ROLES)

# ==========================================
# MOTOR DE INTELIGENCIA ARTIFICIAL (SmartBid AI)
# ==========================================

def calcular_smartbid_ai(costo_unidad, fecha_entrega, proveedor):
    """Evalúa relación costo, días de entrega e historial del proveedor."""
    dias_restantes = (fecha_entrega - date.today()).days
    if dias_restantes <= 0:
        dias_restantes = 1
    
    # Ponderación heurística/predictiva: Historial (50%) + Competitividad Precio (30%) + Velocidad (20%)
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

    # Consulta base según el rol
    if current_user.rol == 'dueno':          # Administrador Principal (ve todo)
        query = ProyectoLote.query
    elif current_user.rol == 'admin':        # Proveedor (solo lotes que él levantó)
        query = ProyectoLote.query.filter_by(admin_id=current_user.id)
    elif current_user.rol == 'proveedor':    # Taller (abiertos + asignados a él)
        query = ProyectoLote.query.filter(
            (ProyectoLote.estado_actual == 'Abierto') | 
            (ProyectoLote.proveedor_asignado_id == current_user.id)
        )
    else:                                    # Empresa Final (solo sus pedidos)
        query = ProyectoLote.query.filter_by(cliente_id=current_user.id)

    # Aplicar filtro de pestaña
    if filtro == 'abiertos':
        query = query.filter(ProyectoLote.estado_actual == 'Abierto')
    elif filtro == 'proceso':
        query = query.filter(ProyectoLote.estado_actual.in_(['Traslado', 'Elaboracion', 'Finalizacion']))
    elif filtro == 'espera':
        query = query.filter(ProyectoLote.estado_actual == 'Espera')

    lotes = query.order_by(ProyectoLote.id.desc()).all()

    # Métricas financieras para el Dueño
    total_invertido = sum(
        (l.cantidad_prendas * l.costo_unitario_acordado) 
        for l in ProyectoLote.query.filter(ProyectoLote.costo_unitario_acordado.isnot(None)).all()
    )
    # Datos para gráficas ejecutivas (solo Admin Principal)
    chart_etapas = {'labels': [], 'data': []}
    chart_talleres = {'labels': [], 'data': []}

    if current_user.rol == 'dueno':
        todos_lotes = ProyectoLote.query.all()
        etapas_bd = ['Abierto', 'Traslado', 'Elaboracion', 'Finalizacion', 'Espera']
        etapas_visibles = ['Abierto', 'Traslado', 'Elaboración', 'Finalización', 'Espera']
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
    
    descripcion = request.form.get('descripcion')
    cantidad = int(request.form.get('cantidad_prendas'))
    cliente_id = int(request.form.get('cliente_id'))
    es_urgente = True if request.form.get('es_urgente') else False

    nuevo_lote = ProyectoLote(
        descripcion=descripcion,
        cantidad_prendas=cantidad,
        cliente_id=cliente_id,
        admin_id=current_user.id,
        es_urgente=es_urgente,
        estado_actual='Abierto'
    )
    db.session.add(nuevo_lote)
    db.session.commit()
    flash('Lote publicado exitosamente en el Marketplace.', 'success')
    return redirect(url_for('dashboard'))

@app.route('/editar_lote/<int:lote_id>', methods=['POST'])
@login_required
def editar_lote(lote_id):
    lote = db.session.get(ProyectoLote, lote_id)
    if not lote or current_user.rol not in ['admin', 'dueno']:
        return redirect(url_for('dashboard'))

    # Proteger que un Proveedor solo edite sus propios lotes
    if current_user.rol == 'admin' and lote.admin_id != current_user.id:
        flash('No tienes permiso para editar este lote.', 'danger')
        return redirect(url_for('dashboard'))

    if lote.estado_actual != 'Abierto':
        flash('Solo se pueden editar lotes que aún están Abiertos.', 'warning')
        return redirect(url_for('dashboard'))

    lote.descripcion = request.form.get('descripcion', lote.descripcion).strip()
    lote.cantidad_prendas = int(request.form.get('cantidad_prendas', lote.cantidad_prendas))
    lote.cliente_id = int(request.form.get('cliente_id', lote.cliente_id))
    lote.es_urgente = True if request.form.get('es_urgente') else False

    db.session.commit()
    flash(f'Lote #{lote.id} actualizado correctamente.', 'success')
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

    # Limpiar notificaciones asociadas para evitar conflictos en PostgreSQL
    Notificacion.query.filter_by(proyecto_id=lote.id).delete()
    db.session.delete(lote)
    db.session.commit()
    flash(f'Lote #{lote.id} cancelado y retirado del Marketplace.', 'info')
    return redirect(url_for('dashboard', filtro=request.args.get('filtro', 'todos')))

@app.route('/postular/<int:lote_id>', methods=['POST'])
@login_required
def postular(lote_id):
    if current_user.rol != 'proveedor':
        return redirect(url_for('dashboard'))
    
    costo = float(request.form.get('costo_unidad'))
    fecha_str = request.form.get('fecha_entrega')
    fecha_entrega = datetime.strptime(fecha_str, '%Y-%m-%d').date()

    score_ia, riesgo_ia = calcular_smartbid_ai(costo, fecha_entrega, current_user)

    nueva_postulacion = Postulacion(
        proyecto_id=lote_id,
        proveedor_id=current_user.id,
        costo_unidad=costo,
        fecha_entrega_propuesta=fecha_entrega,
        score_ia=score_ia,
        riesgo_ia=riesgo_ia
    )
    db.session.add(nueva_postulacion)
    db.session.commit()
    flash(f'Propuesta enviada. SmartBid AI te asignó un índice de confiabilidad de {score_ia}%.', 'info')
    return redirect(url_for('dashboard'))

@app.route('/asignar/<int:postulacion_id>', methods=['POST'])
@login_required
def asignar(postulacion_id):
    if current_user.rol not in ['admin', 'dueno']:
        return redirect(url_for('dashboard'))
    
    postulacion = db.session.get(Postulacion, postulacion_id)
    lote = postulacion.lote
    lote.proveedor_asignado_id = postulacion.proveedor_id
    lote.costo_unitario_acordado = postulacion.costo_unidad
    lote.fecha_entrega_acordada = postulacion.fecha_entrega_propuesta
    lote.estado_actual = 'Traslado'

    evento_inicial = Trazabilidad(
        proyecto_id=lote.id,
        estado='Traslado',
        comentario='Proyecto asignado. Iniciando traslado de insumos al taller proveedor.'
    )
    db.session.add(evento_inicial)
    db.session.commit()
    flash(f'Lote asignado a {postulacion.proveedor.nombre}. Trazabilidad iniciada en etapa: Traslado.', 'success')
    return redirect(url_for('dashboard'))

@app.route('/avanzar_estado/<int:lote_id>', methods=['POST'])
@login_required
def avanzar_estado(lote_id):
    lote = db.session.get(ProyectoLote, lote_id)
    if current_user.rol not in ['admin', 'dueno', 'proveedor']:
        return redirect(url_for('dashboard'))

    orden_etapas = ['Traslado', 'Elaboracion', 'Finalizacion', 'Espera']
    if lote.estado_actual in orden_etapas:
        idx = orden_etapas.index(lote.estado_actual)
        if idx < len(orden_etapas) - 1:
            nuevo_estado = orden_etapas[idx + 1]
            nota_usuario = request.form.get('comentario', '').strip()
            comentario_final = nota_usuario if nota_usuario else f'Avance registrado por {current_user.nombre} ({current_user.rol.capitalize()}).'

            lote.estado_actual = nuevo_estado
            registro = Trazabilidad(
                proyecto_id=lote.id,
                estado=nuevo_estado,
                comentario=comentario_final
            )
            db.session.add(registro)

            # NOTIFICACIÓN AUTOMÁTICA AL LLEGAR A "ESPERA"
            if nuevo_estado == 'Espera':
                # 1. Notificar al cliente final
                if lote.cliente_id:
                    notif_cliente = Notificacion(
                        usuario_id=lote.cliente_id,
                        proyecto_id=lote.id,
                        mensaje=f'Tu Lote #{lote.id} ({lote.descripcion}) está terminado y en Espera. Ya puedes agendar fecha y hora para recogerlo.'
                    )
                    db.session.add(notif_cliente)

                # 2. Notificar a administradores y dueños
                admins = Usuario.query.filter(Usuario.rol.in_(['admin', 'dueno'])).all()
                for admin in admins:
                    notif_admin = Notificacion(
                        usuario_id=admin.id,
                        proyecto_id=lote.id,
                        mensaje=f'El Lote #{lote.id} ({lote.descripcion}) pasó a Espera. Listo para entrega al cliente ({lote.cliente.nombre}).'
                    )
                    db.session.add(notif_admin)

            db.session.commit()
            flash(f'El Lote #{lote.id} avanzó a la etapa: {nuevo_estado}.', 'primary')
    return redirect(url_for('dashboard', filtro=request.args.get('filtro', 'todos')))

@app.route('/agendar_recoleccion/<int:lote_id>', methods=['POST'])
@login_required
def agendar_recoleccion(lote_id):
    lote = db.session.get(ProyectoLote, lote_id)
    if not lote or lote.estado_actual != 'Espera':
        return redirect(url_for('dashboard'))

    if current_user.rol not in ['cliente', 'admin', 'dueno']:
        return redirect(url_for('dashboard'))

    fecha_str = request.form.get('fecha_recoleccion')
    hora_str = request.form.get('hora_recoleccion')

    if fecha_str and hora_str:
        lote.fecha_recoleccion = datetime.strptime(fecha_str, '%Y-%m-%d').date()
        lote.hora_recoleccion = hora_str

        # Registrar en la bitácora de trazabilidad
        registro = Trazabilidad(
            proyecto_id=lote.id,
            estado='Espera',
            comentario=f'Recolección agendada por {current_user.nombre} para el {lote.fecha_recoleccion.strftime("%d/%m/%Y")} a las {hora_str} hrs.'
        )
        db.session.add(registro)

        # Notificar a los administradores si agendó el cliente (o al cliente si agendó un admin)
        if current_user.rol == 'cliente':
            admins = Usuario.query.filter(Usuario.rol.in_(['admin', 'dueno'])).all()
            for admin in admins:
                db.session.add(Notificacion(
                    usuario_id=admin.id,
                    proyecto_id=lote.id,
                    mensaje=f'{current_user.nombre} agendó la recolección del Lote #{lote.id} para el {lote.fecha_recoleccion.strftime("%d/%m/%Y")} a las {hora_str} hrs.'
                ))
        elif lote.cliente_id:
            db.session.add(Notificacion(
                usuario_id=lote.cliente_id,
                proyecto_id=lote.id,
                mensaje=f'Se agendó la entrega de tu Lote #{lote.id} para el {lote.fecha_recoleccion.strftime("%d/%m/%Y")} a las {hora_str} hrs.'
            ))

        db.session.commit()
        flash(f'Recolección del Lote #{lote.id} agendada para el {lote.fecha_recoleccion.strftime("%d/%m/%Y")} a las {hora_str}.', 'success')

    return redirect(url_for('dashboard', filtro=request.args.get('filtro', 'todos')))

@app.route('/comentar_lote/<int:lote_id>', methods=['POST'])
@login_required
def comentar_lote(lote_id):
    lote = db.session.get(ProyectoLote, lote_id)
    if not lote or current_user.rol != 'cliente' or lote.cliente_id != current_user.id:
        return redirect(url_for('dashboard'))

    texto = request.form.get('comentario_cliente', '').strip()
    if texto:
        # Guardar en la bitácora del lote
        registro = Trazabilidad(
            proyecto_id=lote.id,
            estado=lote.estado_actual,
            comentario=f'Comentario de {current_user.nombre} (Empresa Final): "{texto}"'
        )
        db.session.add(registro)

        # Enviar notificación al Taller asignado
        if lote.proveedor_asignado_id:
            db.session.add(Notificacion(
                usuario_id=lote.proveedor_asignado_id,
                proyecto_id=lote.id,
                mensaje=f'Nuevo comentario de {current_user.nombre} en el Lote #{lote.id}: "{texto}"'
            ))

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
        flash(f'Usuario "{nombre}" registrado exitosamente con el rol de {rol}.', 'success')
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
        # Verificar si tiene lotes o postulaciones activas para proteger integridad de BD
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
# EXPORTACIÓN DE REPORTES CSV / EXCEL (DUEÑO)
# ==========================================

@app.route('/exportar_reporte')
@login_required
def exportar_reporte():
    if current_user.rol != 'dueno':
        flash('Solo el Dueño del taller puede descargar reportes financieros.', 'danger')
        return redirect(url_for('dashboard'))

    lotes = ProyectoLote.query.order_by(ProyectoLote.id.desc()).all()

    output = io.StringIO()
    # Agrega BOM para compatibilidad directa con acentos en Excel
    output.write('\ufeff')
    writer = csv.writer(output)

    # Encabezados de la tabla
    writer.writerow([
        'ID Lote',
        'Descripción',
        'Cliente',
        'Proveedor Asignado',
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
            l.id,
            l.descripcion,
            cliente_nombre,
            proveedor_nombre,
            l.cantidad_prendas,
            f"{costo_unit:.2f}",
            f"{total_lote:.2f}",
            prioridad,
            l.estado_actual,
            fecha_crea,
            fecha_ent
        ])

    # Fila de totales al final del reporte
    writer.writerow([])
    writer.writerow([
        'TOTALES', '', '', '',
        total_prendas_global,
        '',
        f"{total_invertido_global:.2f}",
        '', '', '', ''
    ])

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
    data = request.get_json()
    mensaje = data.get('mensaje', '').lower()

    if current_user.rol == 'cliente':
        lotes = ProyectoLote.query.filter_by(cliente_id=current_user.id).all()
    else:
        lotes = ProyectoLote.query.all()

    if not lotes:
        return jsonify({'respuesta': 'Actualmente no tienes lotes registrados en el sistema.'})

    # Respuesta dinámica consultando la base de datos en tiempo real
    resumen = []
    for l in lotes:
        entrega = l.fecha_entrega_acordada.strftime('%d/%m/%Y') if l.fecha_entrega_acordada else 'Pendiente de asignar'
        resumen.append(f"• Lote #{l.id} ({l.descripcion}): etapa [{l.estado_actual}], entrega estimada: {entrega}.")

    texto_lotes = "<br>".join(resumen)
    respuesta = (
        f"Hola <strong>{current_user.nombre}</strong>, consulté la base de datos en tiempo real y este es el estado actual:<br>"
        f"{texto_lotes}"
    )
    return jsonify({'respuesta': respuesta})

# ==========================================
# INICIALIZACIÓN DE DATOS DE PRUEBA (SEED)
# ==========================================

def inicializar_datos():
    with app.app_context():
        db.create_all()
        if not Usuario.query.first():
            usuarios_demo = [
                Usuario(nombre='Dueño del Taller', email='dueno@taller.com', password_hash=generate_password_hash('1234'), rol='dueno'),
                Usuario(nombre='Admin Operativo', email='admin@taller.com', password_hash=generate_password_hash('1234'), rol='admin'),
                Usuario(nombre='Maquilas del Norte (Proveedor A)', email='prov1@taller.com', password_hash=generate_password_hash('1234'), rol='proveedor', puntaje_cumplimiento=96.0),
                Usuario(nombre='Costuras Express (Proveedor B)', email='prov2@taller.com', password_hash=generate_password_hash('1234'), rol='proveedor', puntaje_cumplimiento=78.0),
                Usuario(nombre='Minera Durango S.A. (Cliente)', email='cliente@minera.com', password_hash=generate_password_hash('1234'), rol='cliente')
            ]
            db.session.add_all(usuarios_demo)
            db.session.commit()

            # Lotes iniciales del caso de estudio
            lote1 = ProyectoLote(
                descripcion='Lote de 200 Camisas Polo Bordadas',
                cantidad_prendas=200,
                es_urgente=False,
                admin_id=2,
                cliente_id=5,
                estado_actual='Abierto'
            )
            lote2 = ProyectoLote(
                descripcion='Lote de 100 Overoles de Minería con Reflejante',
                cantidad_prendas=100,
                es_urgente=True,
                admin_id=2,
                cliente_id=5,
                proveedor_asignado_id=3,
                costo_unitario_acordado=185.0,
                fecha_entrega_acordada=date(2026, 11, 25),
                estado_actual='Elaboracion'
            )
            db.session.add_all([lote1, lote2])
            db.session.commit()

            # Postulaciones de ejemplo para Lote 1
            p1 = Postulacion(proyecto_id=1, proveedor_id=3, costo_unidad=85.0, fecha_entrega_propuesta=date(2026, 11, 20), score_ia=91.4, riesgo_ia='Bajo')
            p2 = Postulacion(proyecto_id=1, proveedor_id=4, costo_unidad=79.0, fecha_entrega_propuesta=date(2026, 11, 28), score_ia=74.2, riesgo_ia='Medio')
            
            # Historial de trazabilidad para Lote 2
            t1 = Trazabilidad(proyecto_id=2, estado='Traslado', comentario='Tela gabardina y cintas reflectivas entregadas al proveedor.')
            t2 = Trazabilidad(proyecto_id=2, estado='Elaboracion', comentario='Corte y confección iniciados en taller Maquilas del Norte.')
            
            db.session.add_all([p1, p2, t1, t2])
            db.session.commit()


with app.app_context():
    db.create_all()
    # Si tienes una función para crear las cuentas demo (ej. inicializar_datos()), llámala aquí:
    inicializar_datos()

if __name__ == '__main__':
    app.run(debug=True)