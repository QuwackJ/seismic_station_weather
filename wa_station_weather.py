# Imports
from pathlib import Path
from datetime import datetime, timedelta

import requests
import pandas as pd
import geopandas as gpd
import numpy as np
from shapely.geometry import box
from pyproj import Transformer
from scipy.spatial import cKDTree
from herbie import Herbie


# Constants
TEST_START = datetime(2024, 5, 23)
TEST_END = datetime(2024, 5, 29)

TIGER_STATES_URL = 'https://www2.census.gov/geo/tiger/GENZ2022/shp/cb_2022_us_state_500k.zip'

STATE_NAME = 'Washington'

STATION_URL = 'https://service.earthscope.org/fdsnws/station/1/query'

WA_BBOX = dict( # used to query WA seismic stations from EarthScope
    minlatitude=45.5,
    maxlatitude=49.1,
    minlongitude=-124.8,
    maxlongitude=-116.9
)

GRID_PAD_DEG = 0.5 # padding in degrees (~55 km) added to WA_BBOX for grid candidates to allow cells that have centers just outside WA polygon to be included

MODEL = 'hrrr'
PROJ = ('+proj=lcc +lat_1=38.5 +lat_2=38.5 +lat_0=38.5 +lon_0=-97.5 +x_0=0 +y_0=0 +a=6371229 +b=6371229  +units=m +no_defs')

HALF_SPACING = 1500 # native HRRR grid spacing is 3 km, so half spacing is 1.5 km (in meters)

RECENT_START_CUTOFF = pd.Timestamp('2020-01-01')
MIN_RECENT_ACTIVE_YEARS = 3

OUTPUT_DIR = Path('output')


# Weather variables
HOURLY_SFC_F0 = { # hourly weather variables from HRRR
    'prate': ':PRATE:surface',
    'cloud': ':TCDC:entire atmosphere',
    'humidity': ':RH:2 m above ground'
}

HOURLY_SFC_F1 = { # uses 1 hour forecast to get maximum wind speed
    'max_wind_speed': ':WIND:10 m above ground'
}

SUBHOURLY_SUBH_F1 = { # sub-hourly weather variables from HRRR (summed or averaged over 15-min intervals to get hourly values)
    'precip_15min': ':APCP:surface',
    'ugrd_15min': r':UGRD:10 m above ground:\d+ min fcst',
    'vgrd_15min': r':VGRD:10 m above ground:\d+ min fcst'
}


# Get Washington TIGER polygon
def get_wa_polygon():
    states = gpd.read_file(TIGER_STATES_URL)

    wa = states[states["NAME"] == "Washington"]

    if wa.empty:
        raise ValueError(f'{STATE_NAME} not found in TIGER states file')

    return wa.geometry.to_crs('EPSG:4326').union_all()


# Filtering stations to those that are currently active or recently active
def filter_active_stations(stations):
    # NSF SAGE uses years far in the future that pandas can't process to mean that a station is still active; get the year as raw text before parsing as date
    raw_end = stations['end_time'].astype(str)
    end_year = pd.to_numeric(raw_end.str.extract(r'(\d{4})')[0], errors='coerce')
    current_year = pd.Timestamp.now().year

    # normal datetime parsing for start/end that are within panda's range
    start = pd.to_datetime(stations['start_time'], errors='coerce')
    end = pd.to_datetime(stations['end_time'], errors='coerce')
    today = pd.Timestamp.now().normalize()

    # check if end year is after current year OR if there is no end date (NSF SAGE leaves endtime blank to mean that the station is active)
    no_end_date = stations['end_time'].isna() | (stations['end_time'].astype(str).str.strip() == '')

    # a station is still active if it has an end date in the future, an end year in the future (ex: 2599 or 3000), or no end date at all
    still_active = (end.notna() & (end > today)) | (end_year > current_year) | no_end_date

    # also including stations that have been active for 3+ years since the recent start cutoff (1/1/2020)
    alive_start = start.clip(lower=RECENT_START_CUTOFF)
    years_alive_after_2020 = (end - alive_start).dt.days / 365.25
    long_enough_since_2020 = years_alive_after_2020 >= MIN_RECENT_ACTIVE_YEARS

    # allows stations that are either still active or recently active
    keep = still_active | long_enough_since_2020

    return stations[keep].copy()


# Get Washington seismic stations
def get_wa_stations(wa_polygon):
    # get every seismic station in the US from NSF SAGE and store it
    params = {'format': 'text', 'level': 'station', **WA_BBOX}

    # make the request to NSF SAGE for seismic stations
    response = requests.get(STATION_URL, params=params, timeout=120)
    response.raise_for_status()

    rows = []

    # raw station data as text; clean whitespace and turn into a dictionary
    for line in response.text.splitlines():
        if line.startswith('#') or not line.strip():
            continue

        parts = line.split('|')

        rows.append({
            'network': parts[0],
            'station': parts[1],
            'latitude': float(parts[2]),
            'longitude': float(parts[3]),
            'start_time': parts[6],
            'end_time': parts[7] if parts[7] else None
        })

    station_df = pd.DataFrame(rows)

    # apply the filter to keep only active stations
    station_df = filter_active_stations(station_df)

    # turn the station data into a GeoDataFrame
    station_gdf = gpd.GeoDataFrame(station_df, geometry=gpd.points_from_xy(station_df.longitude, station_df.latitude), crs='EPSG:4326')

    # filter the stations to keep only those within the Washington polygon
    station_gdf = station_gdf[station_gdf.within(wa_polygon)]

    return pd.DataFrame(station_gdf.drop(columns='geometry'))


# Build native 3 km HRRR grid CANDIDATES over Washington (not filtered by WA polygon)
def build_grid_candidates(reference_time):
    # initialize Herbie for the given reference time and model
    H = Herbie(
        reference_time.strftime('%Y-%m-%d %H:%M'),
        model=MODEL,
        product='sfc',
        fxx=0
    )

    # any field works, only used for grid geometry
    grid_data = H.xarray(':TMP:2 m')

    # extract the latitude and longitude values from the grid data
    lats = grid_data.latitude.values.ravel()
    lons = ((grid_data.longitude.values.ravel() + 180) % 360) - 180

    # create a flat index array for the grid points (also used to break ties for nearest cell)
    flat_idx = np.arange(lats.size)

    pad = GRID_PAD_DEG

    bbox_mask = (
        (lats >= WA_BBOX['minlatitude'] - pad) &
        (lats <= WA_BBOX['maxlatitude'] + pad) &
        (lons >= WA_BBOX['minlongitude'] - pad) &
        (lons <= WA_BBOX['maxlongitude'] + pad)
    )

    # apply the bounding box mask to get the indices of grid points within the Washington bounding box
    idx = flat_idx[bbox_mask]

    # create a DataFrame for the grid points within the Washington bounding box
    grid_df = pd.DataFrame({
        'cell_id': [f'wa_cell_{i}' for i in idx],
        'flat_idx': idx,
        'center_lat': lats[idx],
        'center_lon': lons[idx]
    })

    # turn the grid points into a GeoDataFrame
    grid_gdf = gpd.GeoDataFrame(grid_df, geometry=gpd.points_from_xy(grid_df.center_lon, grid_df.center_lat), crs='EPSG:4326')

    grid_gdf_proj = grid_gdf.to_crs(PROJ)

    # reproject the grid points to the specified projection
    grid_gdf['proj_x'] = grid_gdf_proj.geometry.x.values
    grid_gdf['proj_y'] = grid_gdf_proj.geometry.y.values

    # create the grid cell polygons in the projected coordinate system
    grid_gdf_proj['geometry'] = [
        box(
            x - HALF_SPACING,
            y - HALF_SPACING,
            x + HALF_SPACING,
            y + HALF_SPACING
        )
        
        for x, y in zip(grid_gdf_proj.geometry.x, grid_gdf_proj.geometry.y)
    ]

    grid_gdf['geometry'] = grid_gdf_proj.to_crs('EPSG:4326').geometry

    return grid_gdf


# Assign each station to its nearest HRRR cell center
def assign_stations_to_grid(stations_df, grid_gdf):
    # create a transformer to convert station coordinates from EPSG:4326 to the specified projection
    transformer = Transformer.from_crs('EPSG:4326', PROJ, always_xy=True)

    # transform the station coordinates to the specified projection
    sx, sy = transformer.transform(stations_df.longitude.values, stations_df.latitude.values)

    # extract the projected coordinates of the grid cell centers
    cell_xy = grid_gdf[['proj_x', 'proj_y']].to_numpy()

    # create a tree for the grid cell centers to efficiently find the nearest cell for each station
    tree = cKDTree(cell_xy)

    # determine the number of nearest neighbors to consider (up to 4)
    k = min(4, len(grid_gdf))

    # query the tree for the nearest neighbors of each station
    dists, neighbor_pos = tree.query(np.column_stack([sx, sy]), k=k)

    # if only one neighbor is considered, reshape the results to have a second dimension
    if k == 1:
        dists, neighbor_pos = dists[:, None], neighbor_pos[:, None]

    flat_idx_arr = grid_gdf['flat_idx'].to_numpy()
    cell_id_arr = grid_gdf['cell_id'].to_numpy()

    # initialize a list to store the assigned cell IDs for each station
    assigned = []
    for row_dists, row_pos in zip(dists, neighbor_pos):
        # find the minimum distance among the nearest neighbors
        min_dist = row_dists.min()

        # find the indices of the nearest neighbors that are tied for the minimum distance
        tied = row_pos[np.isclose(row_dists, min_dist, atol=1e-6)]

        # break ties by selecting the cell with the lowest flat index
        winner = tied[np.argmin(flat_idx_arr[tied])]

        assigned.append(cell_id_arr[winner])

    out = stations_df.copy()
    out['cell_id_3km'] = assigned

    occupied = grid_gdf[grid_gdf.cell_id.isin(out.cell_id_3km)].copy()

    return out, occupied


# Pull weather for occupied cells
def _extract_flat(da):
    # flatten a Herbie-returned field into a 1D array matching flat_idx order
    if hasattr(da, 'data_vars'):
        # select the first variable if multiple are present
        da = da[list(da.data_vars)[0]]

    return da.values.reshape(-1)

def _subhourly_steps(ds, cycle_time): # HRRR's subh bundles 4 time steps (15, 30, 45, 60 minutes past the cycle time) per file
    # handle the case where multiple hypercubes are returned for a single subhourly step search string
    if isinstance(ds, list):
        print(f'Warning: {len(ds)} hypercubes returned for one subhourly step '
              f'search string at cycle {cycle_time} -- search string is '
              f'ambiguous. Picking the one with a 4-step dim; '
              f'tighten the GRIB search string to fix this properly')

        # extract the first variable from each hypercube if multiple are present
        candidates = [d[list(d.data_vars)[0]] if hasattr(d, 'data_vars') else d for d in ds]

        # filter out hypercubes that do not have 4 time steps (not the 15-minute subhourly steps)
        with_four_steps = [d for d in candidates if 'step' in d.dims and d.sizes['step'] == 4]

        if with_four_steps:
            ds = with_four_steps[0]
        else:
            ds = candidates[0]
    elif hasattr(ds, 'data_vars'):
        ds = ds[list(ds.data_vars)[0]]

    # if the dataset has a 'step' dimension, extract the values for each step and store them in a dictionary keyed by valid time
    if 'step' in ds.dims:
        out = {}

        # iterate over each step value and extract the corresponding data
        for step_val in ds.step.values:
            valid_time = cycle_time + pd.to_timedelta(step_val)

            out[valid_time] = ds.sel(step=step_val).values.reshape(-1)

        return out

    return {cycle_time + timedelta(hours=1): ds.values.reshape(-1)}

def pull_wa_weather(occupied_gdf, start, end): # actually get weather data per hour per cell
    # get the set of flat indices for the occupied cells
    occupied_idx = set(occupied_gdf.flat_idx)

    records = []

    hour = start

    # iterate over each hour between start and end
    while hour <= end:
        # getting the previous hour's cycle time for variables that rely on the previous hour's forecast
        cycle_time = hour - timedelta(hours=1)

        try:
            # get the current hour's forecast for precipitation rate, cloud cover, and humidity
            H0 = Herbie(hour.strftime('%Y-%m-%d %H:%M'), model=MODEL, product='sfc', fxx=0, overwrite=True)
            f0 = {name: _extract_flat(H0.xarray(s, overwrite=True)) for name, s in HOURLY_SFC_F0.items()}
            n_native = len(next(iter(f0.values())))

            # get the previous hour's forecast for maximum wind speed
            H1 = Herbie(cycle_time.strftime('%Y-%m-%d %H:%M'), model=MODEL, product='sfc', fxx=1, overwrite=True)
            f1 = {name: _extract_flat(H1.xarray(s, overwrite=True)) for name, s in HOURLY_SFC_F1.items()}

            # get the precipitation and wind data data for the 15-minute subhourly steps in the previous hour's forecast
            Hsub = Herbie(cycle_time.strftime('%Y-%m-%d %H:%M'), model=MODEL, product='subh', fxx=1, overwrite=True)
            per_var = {name: _subhourly_steps(Hsub.xarray(s, overwrite=True), cycle_time) for name, s in SUBHOURLY_SUBH_F1.items()}

            # get the set of valid times for each variable
            key_sets = [set(d.keys()) for d in per_var.values()]

            # get the common valid times across all variables
            common_times = set.intersection(*key_sets)

            valid_times = sorted(common_times)

            # check if there are enough valid times for the subhourly steps
            if len(valid_times) < 4:
                print(f'Warning: only {len(valid_times)}/4 subhourly steps '
                      f'available in common across variables at {hour} -- '
                      f'precip sum/wind avg for this hour use fewer steps '
                      f'than usual')
            if not valid_times:
                raise ValueError('No common subhourly valid_times across variables')

            # calculate the hourly precipitation and wind speed averages from the subhourly steps
            precip_hourly = np.sum([per_var['precip_15min'][vt] for vt in valid_times], axis=0)

            speeds_per_step = [
                np.sqrt(per_var['ugrd_15min'][vt]**2 + per_var['vgrd_15min'][vt]**2)
                for vt in valid_times
            ]

            wind_speed_avg_hourly = np.mean(speeds_per_step, axis=0)

            # create a DataFrame for the current hour's data
            hourly_row = pd.DataFrame({
                'flat_idx': np.arange(n_native),
                'datetime': hour,
                'precip_hourly': precip_hourly,
                'prate': f0['prate'],
                'cloud_cover': f0['cloud'],
                'humidity': f0['humidity'],
                'max_wind_speed': f1['max_wind_speed'],
                'wind_speed_avg_hourly': wind_speed_avg_hourly
            })

            records.append(hourly_row[hourly_row.flat_idx.isin(occupied_idx)])

            print(f'pulled {hour}')
        except Exception as e:
            print(f'skipped {hour}: {e}')

        hour += pd.Timedelta(hours=1)

    if not records:
        return pd.DataFrame()

    # combine all hourly records into a single DataFrame
    combined = pd.concat(records, ignore_index=True)
    combined['cell_id'] = 'wa_cell_' + combined.flat_idx.astype(str)
    combined = combined.drop(columns='flat_idx')

    return combined


# 10 km/30 km aggregates on top of the native Washington cells
def build_coarse_mapping(grid_gdf, resolution_m):
    df = grid_gdf[['cell_id', 'proj_x', 'proj_y']].copy()

    # assign each native cell to a coarse cell based on its projected coordinates
    df['bin_x'] = (df.proj_x // resolution_m).astype(int)
    df['bin_y'] = (df.proj_y // resolution_m).astype(int)

    # create a unique identifier for each coarse cell based on its bin coordinates
    df['coarse_cell_id'] = f'wa_r{resolution_m}_' + df.bin_x.astype(str) + '_' + df.bin_y.astype(str)

    return df[['cell_id', 'coarse_cell_id']]

def build_coarse_grid_cells(grid_gdf, mapping):
    # merge the mapping with the grid data to get the center coordinates of each native cell
    merged = mapping.merge(grid_gdf[['cell_id', 'center_lat', 'center_lon']], on='cell_id')

    # collapse many rows into one coarse cell
    return merged.groupby('coarse_cell_id', as_index=False).agg(
        center_lat=('center_lat', 'mean'),
        center_lon=('center_lon', 'mean'),
        n_native_cells=('cell_id', 'count')
    ).rename(columns={'coarse_cell_id': 'cell_id'})

def aggregate_weather(weather_df, mapping):
    merged = weather_df.merge(mapping, on='cell_id')

    # how to combine the weather data from several native cells into a single coarse cell
    agg = merged.groupby(['coarse_cell_id', 'datetime'], as_index=False).agg(
        prate = ('prate', 'mean'),
        cloud_cover = ('cloud_cover', 'mean'),
        humidity = ('humidity', 'mean'),
        max_wind_speed = ('max_wind_speed', 'max'),
        wind_speed_avg_hourly = ('wind_speed_avg_hourly', 'mean')
    )

    return agg.rename(columns={'coarse_cell_id': 'cell_id'})

def map_stations_to_coarse(stations_out, mapping, colname):
    m = mapping.rename(columns={'cell_id': 'cell_id_3km', 'coarse_cell_id': colname})

    return stations_out.merge(m, on='cell_id_3km', how='left')


# Write Parquet output
def write_monthly_parquets(weather_df, outdir):
    outdir.mkdir(parents=True, exist_ok=True)

    weather_df = weather_df.copy()

    weather_df['month'] = pd.to_datetime(weather_df['datetime']).dt.strftime('%Y-%m')

    for month, chunk in weather_df.groupby('month'):
        chunk.drop(columns='month').to_parquet(outdir / f'{month}.parquet', index=False)


# Main
if __name__ == '__main__':
    print(f'Test window: {TEST_START} to {TEST_END}')
    OUTPUT_DIR.mkdir(exist_ok=True)

    wa_polygon = get_wa_polygon()
    print('Loaded real Washington state boundary from TIGER')

    stations_df = get_wa_stations(wa_polygon)
    print(f'Found {len(stations_df)} Washington state stations')

    grid_gdf = build_grid_candidates(TEST_START)
    print(f'Built WA grid: {len(grid_gdf)} native 3 km cells')

    stations_out, occupied = assign_stations_to_grid(stations_df, grid_gdf)
    print(f'Occupied cells: {len(occupied)}')

    weather_3km = pull_wa_weather(occupied, TEST_START, TEST_END)

    occupied.drop(columns='geometry').to_parquet(OUTPUT_DIR / 'grid_cells_3km.parquet', index=False)
    write_monthly_parquets(weather_3km, OUTPUT_DIR / 'weather_3km')

    for res_m, label in [(10_000, '10km'), (30_000, '30km')]:
        mapping = build_coarse_mapping(occupied, res_m)

        coarse_cells = build_coarse_grid_cells(occupied, mapping)
        coarse_cells.to_parquet(OUTPUT_DIR / f'grid_cells_{label}.parquet', index=False)

        weather_coarse = aggregate_weather(weather_3km, mapping)
        write_monthly_parquets(weather_coarse, OUTPUT_DIR / f'weather_{label}')

        stations_out = map_stations_to_coarse(stations_out, mapping, colname=f'cell_id_{label}')

    stations_out.to_parquet(OUTPUT_DIR / 'wa_stations.parquet', index=False)
    print('Done')