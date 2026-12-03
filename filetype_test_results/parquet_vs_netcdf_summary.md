# Parquet vs NetCDF Benchmark - Washington Data

Rows: 23,927,904 | Cells: 546 | 
Time range: 2020-01-01 to 2024-12-31

## Storage

| Format | Build time (s) | Size (MB) |
|---|---|---|
| Parquet | 6.89 | 905.5 |
| NetCDF | 27.16 | 865.7 |

## Access and Analysis Timings

| Operation | Format | First run (s) | Average (s) |
|---|---|---|---|
| full_load | parquet | 0.3925 | 0.2291 |
| full_load | netcdf | 3.7068 | 3.6391 |
| point_query_one_cell | parquet | 0.0157 | 0.0118 |
| point_query_one_cell | netcdf | 0.0626 | 0.0605 |
| time_range_one_month | parquet | 0.186 | 0.1786 |
| time_range_one_month | netcdf | 0.2414 | 0.2378 |
| random_50_cells | parquet | 0.1563 | 0.1597 |
| random_50_cells | netcdf | 1.9909 | 1.9829 |
| per_cell_mean_max | parquet | 0.3683 | 0.3666 |
| per_cell_mean_max | netcdf | 3.663 | 3.6109 |
| monthly_aggregation | parquet | 3.4887 | 3.4992 |
| monthly_aggregation | netcdf | 10.0057 | 9.9169 |
| threshold_filter_count | parquet | 0.1387 | 0.1357 |
| threshold_filter_count | netcdf | 0.6951 | 0.6835 |
| join_station_data | parquet | 0.4691 | 0.4751 |
| join_station_data | netcdf | 3.9214 | 3.9133 |