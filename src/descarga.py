"""
descarga.py — Ingesta y validación modular de corridas de WeatherNext 3.

__author__: "Duvan Nieves"
__copyright__: "Duvan Nieves Ruiz"
__version__: "0.3.3"
__maintaner__: "Duvan Nieves Ruiz"
__email__: "dnieves.sci@gmail.com"
__status__: "Developer"
__changues__:
    - [2026-12-10][Duvan]: Compresión float16 + Blosc(bitshuffle, zstd5) y SSRD en W/m2.
    - [2026-11-08][Duvan]: Escritura in-place por region si init_time ya existe.
    - [2026-11-08][Duvan]: Inicializacion perezosa (Dask compute=False) sin uso de RAM.
    - [2026-11-08][Duvan]: Inicializacion atomica de variables nuevas (5 km) en append.
    - [2026-10-29][Duvan]: Soporte para streaming de todas las 126 variables.
"""

from shutil import rmtree
from os.path import exists
from dask.array import full
from obstore.store import GCSStore
from zarr.storage import ObjectStore
from xarray import Dataset, open_zarr
from zarr.codecs import BloscCodec, BloscShuffle
from numpy import datetime64, float16, nan, timedelta64, where

#%% CONFIGURACIÓN CANÓNICA
lat_min    = -5.0
lat_max    = 16.5
lon_min    = 275.0
lon_max    = 300.0
bucket_wn3 = 'weathernext3_statistics_spatial'

#%% FUNCIONES DE INGESTA
def verificar_corrida_local(ruta_zarr, init_time):
    """
    Verifica si una corrida específica ya existe en el Zarr local.

    Parameters
    ----------
    ruta_zarr : str
        Ruta absoluta al almacén Zarr local.
    init_time : str or numpy.datetime64
        Fecha y hora de inicialización de la corrida a verificar.

    Returns
    -------
    bool
        True si la corrida ya se encuentra en el almacén, False si no existe.
    """
    if not exists(ruta_zarr):
        return False
    ds_local = open_zarr(ruta_zarr)
    return datetime64(init_time) in ds_local['init_time'].values


def existe_en_gcs(run_id):
    """
    Verifica si una corrida existe publicada en Google Cloud Storage.

    Parameters
    ----------
    run_id : str
        Identificador de la corrida (ej. '20261029_12hr_01_preds').

    Returns
    -------
    bool
        True si la corrida existe en GCS, False en caso contrario.
    """
    prefix_run = f'weathernext_3_0_0_statistics/zarr/2026_to_present/{run_id}/predictions.zarr'
    try:
        open_zarr(ObjectStore(GCSStore(bucket=bucket_wn3, prefix=prefix_run)))
        return True
    except Exception:
        return False


def descargar_corrida_wn3(run_id, lead_horas=360, tipo_vars='all'):
    """
    Descarga y recorta una corrida de WeatherNext 3 desde Google Cloud Storage.

    Parameters
    ----------
    run_id : str
        Identificador de la corrida (ej. '20261029_12hr_01_preds').
    lead_horas : int, optional
        Horizonte máximo de pronóstico en horas (por defecto 360).
    tipo_vars : str, optional
        'all' para las 126 variables o 'precipitation' para precipitación.

    Returns
    -------
    xarray.Dataset
        Dataset recortado con dimensión 'init_time' para Colombia.
    """
    prefix_run = f'weathernext_3_0_0_statistics/zarr/2026_to_present/{run_id}/predictions.zarr'
    ds_remote  = open_zarr(ObjectStore(GCSStore(bucket=bucket_wn3, prefix=prefix_run)))
    vars_sel   = list(ds_remote.data_vars) if tipo_vars == 'all' else [v for v in ds_remote.data_vars if 'precipitation' in v]
    return (ds_remote[vars_sel]
        .sel(lat_0p1=slice(lat_min, lat_max), lon_0p1=slice(lon_min, lon_max),
             lat_0p05=slice(lat_min, lat_max), lon_0p05=slice(lon_min, lon_max),
             lead_time=slice(timedelta64(1, 'h'), timedelta64(lead_horas, 'h')))
        .expand_dims('init_time'))


def apilar_corrida_zarr(ds_nueva, ruta_zarr, ruta_tmp=None):
    """
    Escribe o añade de forma atómica una corrida al almacén Zarr local.

    Parameters
    ----------
    ds_nueva : xarray.Dataset
        Dataset recortado con dimensión 'init_time' a almacenar.
    ruta_zarr : str
        Ruta absoluta al almacén Zarr de destino.
    ruta_tmp : str, optional
        Ruta temporal de staging para garantizar escritura atómica.

    Returns
    -------
    None
    """
    ds_nueva['init_time'].encoding['units'] = 'hours since 2026-10-22 00:00:00'
    ds_nueva['init_time'].encoding['dtype'] = 'int64'
    codec_f16 = BloscCodec(cname='zstd', clevel=5, shuffle=BloscShuffle.bitshuffle)
    ds_conv   = ds_nueva.copy()
    for v in list(ds_conv.data_vars):
        da    = ds_conv[v]
        attrs = dict(da.attrs)
        if 'surface_solar_radiation_downwards_1hr' in v and attrs.get('units') != 'W m-2':
            da = da / 3600.0
            attrs['units'] = 'W m-2'
        da = da.astype(float16)
        da.attrs = attrs
        da.encoding = {'dtype': 'float16', 'compressors': (codec_f16,)}
        if 'chunks' in ds_nueva[v].encoding:
            da.encoding['chunks'] = ds_nueva[v].encoding['chunks']
        ds_conv[v] = da
    ds_nueva = ds_conv
    if ruta_tmp:
        rmtree(ruta_tmp, ignore_errors=True)
        ds_nueva.to_zarr(ruta_tmp, mode='w')
    if not exists(ruta_zarr):
        ds_nueva.to_zarr(ruta_zarr, mode='w')
    else:
        ds_existente   = open_zarr(ruta_zarr)
        vars_faltantes = [v for v in ds_nueva.data_vars if v not in ds_existente.data_vars]
        if vars_faltantes:
            n_prev    = len(ds_existente.init_time)
            dict_init = {}
            for mv in vars_faltantes:
                da       = ds_nueva[mv]
                dims_mv  = ('init_time',) + tuple(d for d in da.dims if d != 'init_time')
                shape_mv = (n_prev,) + tuple(len(ds_nueva[d]) for d in da.dims if d != 'init_time')
                chks_mv  = da.encoding.get('chunks') or ((1,) + shape_mv[1:])
                dict_init[mv] = (dims_mv, full(shape_mv, nan, chunks=chks_mv, dtype=da.dtype))
            coords_nuevas = {d: ds_nueva[d] for mv in vars_faltantes for d in ds_nueva[mv].dims if d not in ds_existente.coords}
            if coords_nuevas:
                Dataset(coords=coords_nuevas).to_zarr(ruta_zarr, mode='a')
            Dataset(dict_init).to_zarr(ruta_zarr, mode='a', compute=False)
        t_nuevo = ds_nueva.init_time.values[0]
        idxs    = where(ds_existente.init_time.values == t_nuevo)[0]
        if len(idxs) > 0:
            idx = int(idxs[0])
            ds_nueva.drop_vars(list(ds_nueva.coords)).to_zarr(ruta_zarr, region={'init_time': slice(idx, idx + 1)})
        else:
            ds_nueva.to_zarr(ruta_zarr, mode='a', append_dim='init_time')
    if ruta_tmp:
        rmtree(ruta_tmp, ignore_errors=True)
