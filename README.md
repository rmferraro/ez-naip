# ez-naip

A focused CLI for downloading USDA NAIP compressed county mosaics from the
public NRCS Box share and converting their MrSID imagery to
JPEG-compressed Cloud-Optimized GeoTIFFs (COGs). The Box share is public: no
Box account, login, API token, or SDK is required.

## Install

```bash
pipx install ez-naip   # or: pip install ez-naip
```

Local output needs no additional storage packages. Install the backend for the
cloud provider used by `-o`:

```bash
pip install 'ez-naip[s3]'      # Amazon S3 and S3-compatible storage
pip install 'ez-naip[gcs]'     # Google Cloud Storage
pip install 'ez-naip[azure]'   # Azure Blob Storage / Data Lake
pip install 'ez-naip[cloud]'   # all three backends
```

Cloud authentication comes from the selected fsspec backend's normal
environment variables, credential files, profiles, or fsspec configuration.
Credentials are not accepted as command-line options.

Conversion requires Docker primarily because NAIP source archives use MrSID.
The MrSID driver is not included in standard recent GDAL builds, and compiling
a current GDAL release with MrSID support is a difficult, specialized setup.
Using the prebuilt `klokantech/gdal` image keeps that complexity out of this
package and provides a predictable MrSID decoder.

Because Docker is already required for decoding, `ez-naip` also runs
`nearblack`, reprojection, and COG creation in
`ghcr.io/osgeo/gdal:ubuntu-small-latest`. Keeping every GDAL operation in a
container avoids host GDAL installation, driver, and version headaches. Images
are pulled automatically when missing.

Docker must be installed and running, and the `docker` command and daemon
socket must be accessible to the user running `ez-naip`. Run `docker info` from
the same shell to verify access. Docker is not required when using
`--no-convert` to download and extract MrSID files only.

Each container is started with `--rm` and a label unique to the current
`ez-naip` invocation. On an unsuccessful exit, including Ctrl-C, SIGTERM,
SIGHUP, or an unexpected exception, `ez-naip` force-removes only containers
with that invocation's label before waiting for conversion workers to unwind.
Successful containers continue to remove themselves normally. Like any process
cleanup handler, this cannot run after SIGKILL, a host crash, or loss of the
Docker daemon.

## Usage

`download` is the only command and processes one state per run:

```bash
# Preview matching archives and their total size
ez-naip download --state RI --dry-run

# Download every available Rhode Island year
ez-naip download --state RI -o ./naip

# Select years and JPEG quality
ez-naip download --state RI -y 2023 -y 2021 --jpeg-quality 85 -o ./naip

# Reproject the final COGs
ez-naip download --state RI -y 2023 --t-srs EPSG:5070 -o ./naip

# Stage conversion locally, then publish final COGs to S3
ez-naip download --state RI -y 2023 -o s3://my-bucket/naip

# Put cloud staging on a disk with enough scratch space
ez-naip download --state RI -y 2023 -o gs://my-bucket/naip \
  --temp-dir /mnt/naip-scratch

# Download and extract MrSID files without Docker
ez-naip download --state RI -y 2016 --no-convert -o ./naip

# Keep an append-only record of per-file timings and detailed failures
ez-naip download --state RI -y 2023 -o ./naip --log-file ./ez-naip.log
```

Run `ez-naip download --help` for the complete option list.

## Processing Pipeline

Each archive is handled independently:

1. Stream the zip from Box to a `.part` file, then rename it atomically.
2. Extract the MrSID and run `gdal_translate` in `klokantech/gdal`, producing a
   JPEG-compressed intermediate GeoTIFF.
3. Run `nearblack -setmask` in the modern GDAL image and write a
   JPEG-compressed GeoTIFF.
4. Run `gdalwarp -of COG` on the masked image, adding `-t_srs` only when
   requested. The final COG remains JPEG-compressed and preserves the dataset
   mask.
5. For cloud output, upload the complete local COG to a unique temporary object,
   verify its size, promote it to the final object name, and verify it again.
6. Delete local staging only after the final cloud object is confirmed.

Three-band natural-color, color-infrared, and RGB-fallback intermediates use
`PHOTOMETRIC=YCBCR` with pixel interleaving. This substantially reduces their
scratch footprint compared with RGB JPEG or lossless DEFLATE. Four-band
multispectral intermediates remain pixel-interleaved JPEG but omit YCbCr,
because GDAL only permits `PHOTOMETRIC=YCBCR` for three-band rasters.

While the workflow runs, a live table shows one row per archive. Local
conversion rows contain `Download`, `MrSID conversion`, `Nearblack`, and `Warp`
columns; cloud destinations add `Upload`. An animated indicator marks the active
stage, completed stages show their runtime, and cached or resumed stages are
identified without inventing a runtime. A checked row is completely finished,
while a failed row is marked in red. The progress bar below the table advances
once per completed or resumed stage, for a total of files multiplied by stages.
Interactive terminals use a resize-aware alternate screen while work is active,
then print the final table back to normal terminal history. With `--no-convert`,
the table contains `Download` and `Extract` instead.

Use `--log-file PATH` to append a durable record of the run to a local text
file. The log records the selection and run configuration, plus every archive's
started, completed, skipped, or failed stages. Completed stages include their
exact runtime in seconds, while failed stages include elapsed time, the Python
traceback, and complete captured Docker/GDAL stdout and stderr. Each invocation
adds its own start and completion/failure markers, so reusing one path preserves
earlier runs. Logging is optional and does not change the live table or output
layout.

### Why `nearblack`?

The MrSID files published on Box do not define NoData, even though the imagery
is surrounded by a black collar outside its valid footprint. Simply declaring
every RGB `(0, 0, 0)` pixel to be NoData would also discard legitimate black
pixels within the image, such as deep shadows and very dark surfaces.
`nearblack` instead works inward from the raster edges to identify the
near-black collar and, with `-setmask`, marks those pixels invalid in a dataset
mask. This removes the unwanted border during warping and downstream
mosaicking while preserving black pixels that are part of the actual imagery.

Outputs use the archive basename:

```text
{output-dir}/{year}/{state}/{archive-basename}.tif
```

For example,
`naip/2023/oh/ortho_1-1_hm_s_oh145_2023_1.tif`.

The same relative layout is used below a cloud prefix. With
`-o s3://my-bucket/naip`, the example becomes
`s3://my-bucket/naip/2023/oh/ortho_1-1_hm_s_oh145_2023_1.tif`.

Temporary archives and GeoTIFFs live under the adjacent `src/` directory.
Successful outputs are skipped on later runs, and an interrupted conversion
resumes from the latest complete intermediate. Use `--keep-zip`, `--keep-sid`,
or `--keep-src` to preserve inputs and intermediates.

For cloud destinations, all Box downloads and GDAL stages run in a deterministic
local staging directory under the system temporary directory. Set `--temp-dir`
or `EZNAIP_TEMP_DIR` to choose another scratch disk. A completed COG is uploaded
while its ZIP, SID, and intermediate TIFFs remain available. Only after the
final cloud object is verified are all of that archive's local files removed,
before the conversion worker starts another archive. This bounds scratch usage
by `--convert-workers`. A fully successful run removes its complete staging
tree. If conversion or upload fails, staging is retained and its path is
printed; re-running the same destination and dataset selection resumes from the
latest intermediate or retries an already completed local COG. Different
dataset selections use isolated staging trees.

Cloud output uploads final COGs only. `--no-convert`, `--keep-zip`, `--keep-sid`,
and `--keep-src` therefore require a local `-o` destination.

## Selection and Runtime Notes

- Omit `--year` to process every year available for the state.
- The default product preference is 4-band (`m`), then natural color (`n`),
  then color infrared (`c`). With `--product n`, a missing natural-color county
  falls back to the RGB bands of its 4-band archive.
- `--workers` controls concurrent downloads; `--convert-workers` controls
  concurrent GDAL pipelines and cloud uploads. Cache and warp memory are per
  conversion worker.
- Box folder listings are cached for seven days in `~/.cache/ez-naip/`;
  `--refresh` forces a new crawl.
- `EZNAIP_GDAL_IMAGE`, `EZNAIP_MODERN_IMAGE`, `EZNAIP_GDAL_CACHEMAX`, and
  `EZNAIP_WARP_MEMORY` override the corresponding processing defaults.
- `EZNAIP_TEMP_DIR` sets the parent directory for cloud staging; `--temp-dir`
  takes precedence.
