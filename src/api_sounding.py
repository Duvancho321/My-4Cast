"""
api_sounding.py — Microservicio FastAPI de sondeo puntual sobre mallas Zarr de pronóstico meteorológico.

__author__: "Duvan Nieves"
__copyright__: "Duvan Nieves Ruiz"
__version__: "0.2.5"
__maintaner__: "Duvan Nieves Ruiz"
__email__: "dnieves.sci@gmail.com"
__status__: "Developer"
__changues__:
    - [2026-11-14][Duvan]: Percentiles p10/p50/p90 IMERG y experimental.
    - [2026-11-08][Duvan]: Consulta puntual t2m en malla 5 km station head si existe.
    - [2026-11-08][Duvan]: Acumulado PPT con paso real.
    - [2026-11-07][Duvan]: Reload solo local; CORS sin credenciales.
    - [2026-11-06][Duvan]: Formato de hemisferio en nombre y altitud null para sondeos puntuales.
    - [2026-11-06][Duvan]: Rate limiting sliding window por IP y telemetría de monitoreo.
    - [2026-11-05][Duvan]: Servicio asíncrono con LRU cache y headers CDN.
"""

from time import time
from json import dumps
from threading import Lock
from xarray import open_zarr
from asyncio import Semaphore
from pandas import to_datetime
from functools import lru_cache
from os.path import exists, getmtime
from src.modelos import modelos_colombia
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool
from fastapi import FastAPI, HTTPException, Query, Request, Response
from numpy import abs, arctan2, argmin, array, cos, cumsum, deg2rad, diff, isnan, maximum, nan_to_num, pi, rad2deg, round, sin, timedelta64, zeros

#%% CONFIGURACIÓN DE PARÁMETROS Y CONTROL DE CONCURRENCIA
app            = FastAPI(title='My-4Cast Sounding API', version='0.2.0')
tiempo_inicio  = time()
semaforo_disco = Semaphore(8)
lock_modelos   = Lock()
cache_modelos  = {}
registro_ips   = {}
stats_api      = {'total_req': 0, 'rate_limited': 0}
LIMITE_RPM     = 60
VENTANA_S      = 60.0

app.add_middleware(
    CORSMiddleware,
    allow_origins=['*'],
    allow_credentials=False,
    allow_methods=['GET', 'OPTIONS'],
    allow_headers=['*'])

#%% CONTROL DE TASA (RATE LIMITING) POR CLIENTE
def verificar_rate_limit(request: Request):
    ip = request.headers.get('cf-connecting-ip')
    if not ip:
        xff = request.headers.get('x-forwarded-for')
        ip = xff.split(',')[0].strip() if xff else (request.client.host if request.client else '127.0.0.1')

    ahora   = time()
    ventana = ahora - VENTANA_S
    tiempos = [t for t in registro_ips.get(ip, []) if t > ventana]
    if len(tiempos) >= LIMITE_RPM:
        stats_api['rate_limited'] += 1
        raise HTTPException(
            status_code=429,
            detail='Límite de solicitudes alcanzado (máx 60/min). Reintente en breve.',
            headers={'Retry-After': '30'})

    tiempos.append(ahora)
    registro_ips[ip] = tiempos
    stats_api['total_req'] += 1

    if len(registro_ips) > 2000:
        for k in list(registro_ips.keys()):
            registro_ips[k] = [t for t in registro_ips[k] if t > ventana]
            if not registro_ips[k]:
                del registro_ips[k]

#%% GESTIÓN DE MODELOS EN MEMORIA
def obtener_modelo(model_id):
    if model_id not in modelos_colombia:
        return None
    cfg  = modelos_colombia[model_id]
    ruta = cfg['ruta_zarr']
    if not exists(ruta):
        return None
    mtime = getmtime(ruta)
    with lock_modelos:
        if model_id in cache_modelos and cache_modelos[model_id]['mtime'] == mtime:
            return cache_modelos[model_id]

        ds     = open_zarr(ruta)
        latest = None
        for idx in range(len(ds.init_time) - 1, -1, -1):
            cand   = ds.isel(init_time=idx)
            sample = cand['temperature_2m_p50'].isel(lat_0p1=len(cand.lat_0p1) // 2, lon_0p1=len(cand.lon_0p1) // 2).values
            if not isnan(sample).all():
                if model_id != 'wn3' or (not isnan(sample).any() and len(sample) == 360):
                    latest = cand
                    break
        if latest is None:
            return None

        init_utc_raw = latest.init_time.values
        lead_horas   = [int(td / timedelta64(1, 'h')) for td in latest.lead_time.values]
        dts          = to_datetime([init_utc_raw + timedelta64(h, 'h') for h in lead_horas])
        theta_d      = 2 * pi * (dts.day_of_year.values - 1) / 365.0
        rc_dis       = 1.00011 + 0.034221 * cos(theta_d) + 0.00128 * sin(theta_d) + 0.000719 * cos(2 * theta_d) + 0.000077 * sin(2 * theta_d)
        rc_dec       = 0.006918 - 0.39912 * cos(theta_d) + 0.070257 * sin(theta_d) - 0.006758 * cos(2 * theta_d) + 0.000907 * sin(2 * theta_d) - 0.002697 * cos(3 * theta_d) + 0.00148 * sin(3 * theta_d)
        utc_hour     = dts.hour.values + dts.minute.values / 60.0

        cache_modelos[model_id] = {
            'cand': latest,
            'mtime': mtime,
            'cfg': cfg,
            'lead_horas': lead_horas,
            'n_frames': len(lead_horas),
            'rc_dis': rc_dis,
            'rc_dec': rc_dec,
            'utc_hour': utc_hour,
            'paso_f': diff([0] + lead_horas) if cfg['paso_h'] < 24 else 1.0
        }
        return cache_modelos[model_id]

#%% EXTRACCIÓN Y SERIALIZACIÓN OPTIMIZADA CON CACHÉ LRU
@lru_cache(maxsize=4096)
def extraer_sondeo_json(model_id, iy, ix, iy5, ix5):
    entry = obtener_modelo(model_id)
    if entry is None:
        return None

    cand     = entry['cand']
    cfg      = entry['cfg']
    n_frames = entry['n_frames']
    pt       = cand.isel(lat_0p1=iy, lon_0p1=ix)
    pt_05    = cand.isel(lat_0p05=iy5, lon_0p05=ix5) if 'lat_0p05' in cand.coords else pt
    t_var    = 'station_head_temperature_2m' if ('station_head_temperature_2m_p50' in cand.data_vars and not isnan(pt_05['station_head_temperature_2m_p50'].values).all()) else 'temperature_2m'
    pt_t     = pt_05 if t_var.startswith('station_head') else pt

    actual_lat = float(pt_t.lat_0p05.values if hasattr(pt_t, 'lat_0p05') else pt.lat_0p1.values)
    actual_lon = float(pt_t.lon_0p05.values if hasattr(pt_t, 'lon_0p05') else pt.lon_0p1.values)
    if actual_lon > 180:
        actual_lon -= 360.0

    ceros_pt = zeros(n_frames, dtype=float)
    t2m_p50  = round(nan_to_num(pt_t[f'{t_var}_p50'].values.astype(float) - 273.15, nan=20.0), 1).tolist()
    t2m_p10  = round(nan_to_num(pt_t[f'{t_var}_p10'].values.astype(float) - 273.15, nan=15.0), 1).tolist()
    t2m_p90  = round(nan_to_num(pt_t[f'{t_var}_p90'].values.astype(float) - 273.15, nan=25.0), 1).tolist()

    ppt_p50  = round(nan_to_num(pt['total_precipitation_1hr_p50'].values.astype(float) * 1000.0, nan=0.0), 2).tolist()
    ppt_p10  = round(nan_to_num(pt['total_precipitation_1hr_p10'].values.astype(float) * 1000.0, nan=0.0), 2).tolist()
    ppt_p90  = round(nan_to_num(pt['total_precipitation_1hr_p90'].values.astype(float) * 1000.0, nan=0.0), 2).tolist()

    wspd_p50 = round(nan_to_num(pt['wind_speed_10m_p50'].values.astype(float), nan=2.0), 1).tolist()
    wspd_p10 = round(nan_to_num(pt['wind_speed_10m_p10'].values.astype(float), nan=1.0), 1).tolist()
    wspd_p90 = round(nan_to_num(pt['wind_speed_10m_p90'].values.astype(float), nan=4.0), 1).tolist()

    u    = nan_to_num(pt['u_component_of_wind_10m_p50'].values.astype(float), nan=0.0)
    v    = nan_to_num(pt['v_component_of_wind_10m_p50'].values.astype(float), nan=0.0)
    wdir = round((180 + rad2deg(arctan2(u, v))) % 360, 0).astype(int).tolist()

    f_rad     = 1.0 if ('surface_solar_radiation_downwards_1hr_p50' in pt and pt['surface_solar_radiation_downwards_1hr_p50'].attrs.get('units') == 'W m-2') else 1.0 / 3600.0
    rad_p50   = round(nan_to_num(pt['surface_solar_radiation_downwards_1hr_p50'].values.astype(float) * f_rad, nan=0.0), 0).astype(int).tolist()
    cld_p50   = round(nan_to_num(pt['total_cloud_cover_p50'].values.astype(float) * 100.0, nan=50.0), 0).astype(int).tolist() if 'total_cloud_cover_p50' in pt else ceros_pt.astype(int).tolist()
    cldl_p50  = round(nan_to_num(pt['low_cloud_cover_p50'].values.astype(float) * 100.0, nan=0.0), 0).astype(int).tolist() if 'low_cloud_cover_p50' in pt else ceros_pt.astype(int).tolist()
    cldm_p50  = round(nan_to_num(pt['medium_cloud_cover_p50'].values.astype(float) * 100.0, nan=0.0), 0).astype(int).tolist() if 'medium_cloud_cover_p50' in pt else ceros_pt.astype(int).tolist()
    cldh_p50  = round(nan_to_num(pt['high_cloud_cover_p50'].values.astype(float) * 100.0, nan=0.0), 0).astype(int).tolist() if 'high_cloud_cover_p50' in pt else ceros_pt.astype(int).tolist()
    imerg_p50 = round(nan_to_num(pt['imerg_tp_1hr_p50'].values.astype(float) * 1000.0, nan=0.0), 2).tolist() if 'imerg_tp_1hr_p50' in pt else ppt_p50
    imerg_p10 = round(nan_to_num(pt['imerg_tp_1hr_p10'].values.astype(float) * 1000.0, nan=0.0), 2).tolist() if 'imerg_tp_1hr_p10' in pt else imerg_p50
    imerg_p90 = round(nan_to_num(pt['imerg_tp_1hr_p90'].values.astype(float) * 1000.0, nan=0.0), 2).tolist() if 'imerg_tp_1hr_p90' in pt else imerg_p50
    exptp_p50 = round(nan_to_num(pt['experimental_tp_1hr_p50'].values.astype(float) * 1000.0, nan=0.0), 2).tolist() if 'experimental_tp_1hr_p50' in pt else ppt_p50
    exptp_p10 = round(nan_to_num(pt['experimental_tp_1hr_p10'].values.astype(float) * 1000.0, nan=0.0), 2).tolist() if 'experimental_tp_1hr_p10' in pt else exptp_p50
    exptp_p90 = round(nan_to_num(pt['experimental_tp_1hr_p90'].values.astype(float) * 1000.0, nan=0.0), 2).tolist() if 'experimental_tp_1hr_p90' in pt else exptp_p50

    w100_p50 = round(nan_to_num(pt['wind_speed_100m_p50'].values.astype(float), nan=2.0), 1).tolist() if 'wind_speed_100m_p50' in pt else wspd_p50
    u100     = nan_to_num(pt['u_component_of_wind_100m_p50'].values.astype(float), nan=0.0) if 'u_component_of_wind_100m_p50' in pt else u
    v100     = nan_to_num(pt['v_component_of_wind_100m_p50'].values.astype(float), nan=0.0) if 'v_component_of_wind_100m_p50' in pt else v
    wdir100  = round((180 + rad2deg(arctan2(u100, v100))) % 360, 0).astype(int).tolist()

    omega   = deg2rad(15.0 * ((entry['utc_hour'] + actual_lon / 15.0) % 24 - 12.0))
    lat_rad = deg2rad(actual_lat)
    cos_z   = sin(lat_rad) * sin(entry['rc_dec']) + cos(lat_rad) * cos(entry['rc_dec']) * cos(omega)
    rad_toa = round(maximum(0.0, 1361.0 * entry['rc_dis'] * cos_z), 0).astype(int).tolist()

    lat_hem = 'N' if actual_lat >= 0 else 'S'
    lon_hem = 'E' if actual_lon >= 0 else 'W'
    paso_f  = entry['paso_f']
    doc     = {
        'info': {
            'nombre': f'Punto {abs(actual_lat):.3f}°{lat_hem} {abs(actual_lon):.3f}°{lon_hem}',
            'depto': 'Sondeo puntual',
            'lat': round(actual_lat, 4),
            'lon': round(actual_lon, 4),
            'altitud': None,
            'tag': 'Malla 0.1° (~11 km)' if (model_id == 'wn3' and not t_var.startswith('station_head')) else 'Malla ' + cfg['resolucion']
        },
        'temperatura': {'p10': t2m_p10, 'p50': t2m_p50, 'p90': t2m_p90},
        'precipitacion': {
            'p10': ppt_p10,
            'p50': ppt_p50,
            'p90': ppt_p90,
            'acumulada_p10': round(cumsum(array(ppt_p10) * paso_f), 2).tolist(),
            'acumulada': round(cumsum(array(ppt_p50) * paso_f), 2).tolist(),
            'acumulada_p90': round(cumsum(array(ppt_p90) * paso_f), 2).tolist()
        },
        'precipitacion_imerg': {'p10': imerg_p10, 'p50': imerg_p50, 'p90': imerg_p90},
        'precipitacion_exp': {'p10': exptp_p10, 'p50': exptp_p50, 'p90': exptp_p90},
        'viento': {'p10': wspd_p10, 'p50': wspd_p50, 'p90': wspd_p90, 'dir': wdir},
        'viento_100m': {'p50': w100_p50, 'dir': wdir100},
        'radiacion_solar': {'p50': rad_p50, 'teorica': rad_toa},
        'nubosidad': {'p50': cld_p50},
        'nubosidad_baja': {'p50': cldl_p50},
        'nubosidad_media': {'p50': cldm_p50},
        'nubosidad_alta': {'p50': cldh_p50}
    }
    return dumps(doc, ensure_ascii=False, separators=(',', ':'))

#%% RUTAS DEL SERVICIO HTTP
@app.get('/api/sounding')
async def sounding(
    request: Request,
    lat: float = Query(..., ge=-5.0, le=16.5, description='Latitud (-5 a 16.5)'),
    lon: float = Query(..., ge=-85.0, le=-60.0, description='Longitud (-85 a -60)'),
    model: str = Query('wn3', description='Identificador del modelo')):
    verificar_rate_limit(request)
    if model not in modelos_colombia:
        raise HTTPException(status_code=400, detail=f'Modelo {model} no reconocido')

    entry = await run_in_threadpool(obtener_modelo, model)
    if entry is None:
        raise HTTPException(status_code=500, detail='Fallo en extracción de sondeo o modelo no disponible')

    cand  = entry['cand']
    lon_t = 360.0 + lon if lon < 0 else lon
    iy    = int(argmin(abs(cand.lat_0p1.values - lat)))
    ix    = int(argmin(abs(cand.lon_0p1.values - lon_t)))
    iy5   = int(argmin(abs(cand.lat_0p05.values - lat))) if 'lat_0p05' in cand.coords else iy
    ix5   = int(argmin(abs(cand.lon_0p05.values - lon_t))) if 'lon_0p05' in cand.coords else ix

    async with semaforo_disco:
        payload = await run_in_threadpool(extraer_sondeo_json, model, iy, ix, iy5, ix5)

    if payload is None:
        raise HTTPException(status_code=500, detail='Fallo en extracción de sondeo o modelo no disponible')

    return Response(
        content=payload,
        media_type='application/json',
        headers={
            'Cache-Control': 'public, max-age=14400, stale-while-revalidate=3600',
            'Access-Control-Allow-Origin': '*'
        })

@app.get('/api/health')
async def health():
    info_cache = extraer_sondeo_json.cache_info()
    return {
        'status': 'ok',
        'uptime_s': int(time() - tiempo_inicio),
        'total_requests': stats_api['total_req'],
        'rate_limited_count': stats_api['rate_limited'],
        'active_ips': len(registro_ips),
        'modelos_cargados': list(cache_modelos.keys()),
        'lru_hits': info_cache.hits,
        'lru_misses': info_cache.misses,
        'lru_puntos_en_memoria': info_cache.currsize,
        'lru_capacidad_max': info_cache.maxsize
    }

@app.post('/api/reload')
async def reload(request: Request):
    # Solo desde la propia máquina: todo lo que entra por el túnel de Cloudflare trae cf-connecting-ip.
    if request.headers.get('cf-connecting-ip') or (request.client.host if request.client else '') not in ('127.0.0.1', '::1'):
        raise HTTPException(status_code=403, detail='Recarga permitida solo desde el servidor.')
    extraer_sondeo_json.cache_clear()
    cache_modelos.clear()
    return {'status': 'cache limpiada exitosamente'}
