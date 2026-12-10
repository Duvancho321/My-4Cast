"""
migrate_wn3_float16.py — Migración gradual y con baja RAM de colombia_wn3_full.zarr a float16 + Blosc(zstd, bitshuffle) y SSRD en W/m².

__author__: "Duvan Nieves"
__copyright__: "Duvan Nieves Ruiz"
__version__: "0.1.0"
__maintaner__: "Duvan Nieves Ruiz"
__email__: "dnieves.sci@gmail.com"
__status__: "Developer"
__changues__:
    - [2026-12-10][Duvan]: Migración gradual WN3 a float16 + Blosc bitshuffle.
"""

from gc import collect
from shutil import move, rmtree
from os.path import exists, join
from dask.array import empty as da_empty
from xarray import Dataset, open_zarr
from numpy import float16, isnan, uint64
from zarr import open_group as zarr_open
from zarr.codecs import BloscCodec, BloscShuffle

#%% CONFIGURACIÓN DE RUTAS Y CODEC
dir_raw   = '/mnt/datos/dnieves/WN3/raw'
src_zarr  = join(dir_raw, 'colombia_wn3_full.zarr')
dst_zarr  = join(dir_raw, 'colombia_wn3_f16.zarr')
old_zarr  = join(dir_raw, 'colombia_wn3_old_delete.zarr')
done_log  = '/mnt/datos/dnieves/WN3/logs/wn3_f16_done.txt'
codec_f16 = BloscCodec(cname='zstd', clevel=5, shuffle=BloscShuffle.bitshuffle)

#%% INSPECCIÓN DE CICLOS ÍNTEGROS Y CREACIÓN DEL ESQUELETO DESTINO
ds_src     = open_zarr(src_zarr)
valid_idxs = [i for i in range(len(ds_src.init_time)) if exists(join(src_zarr, 'temperature_2m_p50', 'c', str(i)))]
print(f'Ciclos íntegros detectados: {len(valid_idxs)} de {len(ds_src.init_time)} ({str(ds_src.init_time.values[valid_idxs[0]])[:19]} .. {str(ds_src.init_time.values[valid_idxs[-1]])[:19]})', flush=True)

if not exists(dst_zarr):
    coords_out = {k: ds_src.coords[k].isel(init_time=valid_idxs) if 'init_time' in ds_src.coords[k].dims else ds_src.coords[k] for k in ds_src.coords}
    coords_out['init_time'].encoding['units'] = 'hours since 2026-10-22 00:00:00'
    coords_out['init_time'].encoding['dtype'] = 'int64'
    vars_skel = {}
    enc_skel  = {}
    for v in ds_src.data_vars:
        da_v    = ds_src[v]
        dims_v  = da_v.dims
        shape_v = (len(valid_idxs),) + da_v.shape[1:]
        chks_v  = da_v.encoding.get('chunks') or ((1,) + da_v.shape[1:])
        attrs_v = dict(da_v.attrs)
        if 'surface_solar_radiation_downwards_1hr' in v:
            attrs_v['units'] = 'W m-2'
        vars_skel[v] = (dims_v, da_empty(shape_v, chunks=chks_v, dtype=float16))
        enc_skel[v]  = {'dtype': 'float16', 'compressors': (codec_f16,), 'chunks': chks_v}
    ds_skel = Dataset(vars_skel, coords=coords_out, attrs=dict(ds_src.attrs))
    for v in ds_skel.data_vars:
        if 'surface_solar_radiation_downwards_1hr' in v:
            ds_skel[v].attrs['units'] = 'W m-2'
        else:
            ds_skel[v].attrs = dict(ds_src[v].attrs)
    ds_skel.to_zarr(dst_zarr, mode='w', compute=False, encoding=enc_skel)
    print(f'Esqueleto float16 creado en {dst_zarr}', flush=True)

#%% MIGRACIÓN GRADUAL CICLO A CICLO Y VARIABLE A VARIABLE
hechos = set()
if exists(done_log):
    hechos = {int(x.strip()) for x in open(done_log, encoding='utf-8') if x.strip().isdigit()}

z_src    = zarr_open(src_zarr, mode='r')
z_dst    = zarr_open(dst_zarr, mode='r+')
var_list = list(ds_src.data_vars)

for pos, idx in enumerate(valid_idxs):
    if idx in hechos:
        continue
    t_str = str(ds_src.init_time.values[idx])[:19]
    for v in var_list:
        arr = z_src[v][idx, :, :, :]
        if 'surface_solar_radiation_downwards_1hr' in v and ds_src[v].attrs.get('units') != 'W m-2':
            arr = arr / 3600.0
        arr16 = arr.astype(float16)
        z_dst[v][pos, :, :, :] = arr16
        chk_nan_src = int(uint64(isnan(arr16).sum()))
        chk_nan_dst = int(uint64(isnan(z_dst[v][pos, :, :, :]).sum()))
        if chk_nan_src != chk_nan_dst:
            raise RuntimeError(f'Fallo de verificación en {v} idx={idx}: {chk_nan_src} != {chk_nan_dst}')
        del arr, arr16

    for v in var_list:
        ruta_chk = join(src_zarr, v, 'c', str(idx))
        if exists(ruta_chk):
            rmtree(ruta_chk, ignore_errors=True)
    with open(done_log, 'a', encoding='utf-8') as f_log:
        f_log.write(f'{idx}\n')
    collect()
    print(f'[{pos + 1}/{len(valid_idxs)}] Migrado y verificado idx={idx} ({t_str})', flush=True)

#%% INTERCAMBIO ATÓMICO Y VERIFICACIÓN FINAL
ds_chk = open_zarr(dst_zarr)
assert len(ds_chk.init_time) == len(valid_idxs)
assert str(ds_chk['temperature_2m_p50'].dtype) == 'float16'
assert ds_chk['surface_solar_radiation_downwards_1hr_p50'].attrs.get('units') == 'W m-2'
ds_chk.close()

move(src_zarr, old_zarr)
move(dst_zarr, src_zarr)
rmtree(old_zarr, ignore_errors=True)
print('Migración completada exitosamente.', flush=True)
