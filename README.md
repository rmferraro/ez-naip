# ez-naip

A focused CLI for downloading USDA NAIP compressed county mosaics from the
public NRCS Box share and converting their MrSID imagery to
JPEG-compressed Cloud-Optimized GeoTIFFs (COGs). The Box share is public: no
Box account, login, API token, or SDK is required.

## Install

```bash
pipx install ez-naip   # or: pip install ez-naip
```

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

# Download and extract MrSID files without Docker
ez-naip download --state RI -y 2016 --no-convert -o ./naip
```

Run `ez-naip download --help` for the complete option list.

## Processing Pipeline

Each archive is handled independently:

1. Stream the zip from Box to a `.part` file, then rename it atomically.
2. Extract the MrSID and run `gdal_translate` in `klokantech/gdal`, producing a
   lossless intermediate GeoTIFF.
3. Run `nearblack -setmask` in the modern GDAL image and write a
   JPEG-compressed GeoTIFF.
4. Run `gdalwarp -of COG` on the masked image, adding `-t_srs` only when
   requested. The final COG remains JPEG-compressed and preserves the dataset
   mask.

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

Temporary archives and GeoTIFFs live under the adjacent `src/` directory.
Successful outputs are skipped on later runs, and an interrupted conversion
resumes from the latest complete intermediate. Use `--keep-zip`, `--keep-sid`,
or `--keep-src` to preserve inputs and intermediates.

## Selection and Runtime Notes

- Omit `--year` to process every year available for the state.
- The default product preference is 4-band (`m`), then natural color (`n`),
  then color infrared (`c`). With `--product n`, a missing natural-color county
  falls back to the RGB bands of its 4-band archive.
- `--workers` controls concurrent downloads; `--convert-workers` controls
  concurrent GDAL pipelines. Cache and warp memory are per conversion worker.
- Box folder listings are cached for seven days in `~/.cache/ez-naip/`;
  `--refresh` forces a new crawl.
- `EZNAIP_GDAL_IMAGE`, `EZNAIP_MODERN_IMAGE`, `EZNAIP_GDAL_CACHEMAX`, and
  `EZNAIP_WARP_MEMORY` override the corresponding processing defaults.
