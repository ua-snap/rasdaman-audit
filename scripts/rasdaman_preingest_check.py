#!/usr/bin/env python3
"""
rasdaman_preingest_check.py

Catch known wcst_import failures before an ingest, by checking a
general_coverage recipe (netCDF slicer) against its input file(s).

CHECKS
------
  1. Y axis order                                                     ERROR
     A Y axis (lat/latitude/y) whose resolution comes from the file
     ("${netcdf:variable:<y>:resolution}") must DECREASE, north to south.
     Otherwise wcst_import fails with
         Geo resolution for axis 'lat' must be negative. Given: 0.25.
     wrapped in a misleading "Error Code: 404 ... Failed opening connection".
     Fix in a copy of the file: ds.sortby("lat", ascending=False) (xarray) or
     ncpdq -a -lat in.nc out.nc (NCO). Seen on azcot_xy_wcs, 2026-12-16.

  2. gridOrder                                                        ERROR
     Each axis's gridOrder must be its position in the band variable's
     `ncdump -h` dimension list. Axes with "dataBound": false (e.g. a date
     parsed from the filename) are not in the file; for those recipes only
     the relative order of the file's axes is checked.

  3. X before Y                                                     WARNING
     SNAP's CMIP6 coverages store X (lon/x) before Y (lat/y). Coverages stored
     Y first return transposed GeoTIFFs (docs/rasdaman-metadata-into.md,
     Section 8). Whether X-first removes the transposition is not yet tested.

  4. File access (run on the rasdaman host)                           ERROR
     The file must be readable, and every directory above it enterable, by
     the rasdaman/petascope service user. Checked as the "others" permission
     bits, which is conservative (the service user may get access through a
     group). scp -r and rsync -a keep an owner-only (700/600) source mode.
     Fix: chmod -R a+rX <top folder you copied>; inspect with namei -l FILE.

Exit status 1 if any ERROR, else 0.

USAGE
-----
    python3 scripts/rasdaman_preingest_check.py recipe.json
    python3 scripts/rasdaman_preingest_check.py recipe.json --file local.nc --skip-access
    python3 scripts/rasdaman_preingest_check.py --self-test

By default the files are the recipe's input.paths (globs allowed; relative
paths are taken relative to the recipe's folder). Use --file to check a local
copy before copying it to the server, and --skip-access there, since the access
check needs the real path on the server.

Needs `ncdump` on PATH. Python 3.7+, standard library only. Read-only: it never
modifies the recipe or the files.
"""

import argparse
import glob
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile

Y_NAMES = ("lat", "latitude", "y")
X_NAMES = ("lon", "longitude", "x")
NC_VAR_RE = re.compile(r"\$\{netcdf:variable:([^:}]+):")


# --------------------------------------------------------------------------
# reading the file (via ncdump)
# --------------------------------------------------------------------------

def ncdump(args):
    return subprocess.run(["ncdump"] + args, capture_output=True, text=True,
                          check=True).stdout


def band_dims(header, band):
    """Dimension names of variable `band` in `ncdump -h` output, or None."""
    m = re.search(r"^\s*\w+(?:\s+\w+)?\s+" + re.escape(band)
                  + r"\s*\(([^)]*)\)\s*;", header, re.M)
    return [d.strip() for d in m.group(1).split(",")] if m else None


def coord_values(path, var, n=2):
    """First n values of 1-D coordinate variable `var`, from `ncdump -v`."""
    out = ncdump(["-v", var, path])
    data = out.split("data:", 1)[1]
    m = re.search(r"(?<![\w.])" + re.escape(var) + r"\s*=\s*(.*?);", data, re.S)
    if not m:
        return []
    vals = []
    for tok in m.group(1).replace("\n", " ").split(","):
        try:
            vals.append(float(tok))
        except ValueError:
            continue  # "_" (fill) or other non-numeric
        if len(vals) == n:
            break
    return vals


def access_problems(path):
    """Path components the 'others' class cannot read/enter."""
    probs = []
    st = os.stat(path)
    if not st.st_mode & stat.S_IROTH:
        probs.append("%s: not readable by others (mode %s)"
                     % (path, stat.filemode(st.st_mode)))
    d = os.path.dirname(os.path.abspath(path))
    while True:
        st = os.stat(d)
        if not st.st_mode & stat.S_IXOTH:
            probs.append("%s/: not enterable by others (mode %s)"
                         % (d.rstrip("/"), stat.filemode(st.st_mode)))
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return probs


# --------------------------------------------------------------------------
# reading the recipe
# --------------------------------------------------------------------------

def axis_variable(name, ax):
    """The netCDF variable an axis reads from: the first ${netcdf:variable:V:..}
    in its settings, else the axis name itself."""
    for key in ("min", "max", "resolution", "directPositions", "coefficient"):
        m = NC_VAR_RE.search(str(ax.get(key, "")))
        if m:
            return m.group(1)
    return name


def input_files(recipe_path, recipe):
    base = os.path.dirname(os.path.abspath(recipe_path))
    files = []
    for p in recipe.get("input", {}).get("paths", []):
        p = os.path.expanduser(p)
        if not os.path.isabs(p):
            p = os.path.join(base, p)
        hits = sorted(glob.glob(p))
        files.extend(hits if hits else [p])  # keep a miss so it is reported
    return files


# --------------------------------------------------------------------------
# the checks
# --------------------------------------------------------------------------

def check(recipe_path, files=None, skip_access=False):
    """Return (errors, warnings, files_checked)."""
    with open(recipe_path) as fh:
        recipe = json.loads(fh.read(), strict=False)
    cov = recipe["recipe"]["options"]["coverage"]
    sl = cov["slicer"]
    if sl.get("type") != "netcdf":
        raise SystemExit("only netCDF slicers are checked (slicer type: %r)"
                         % sl.get("type"))
    axes = sl["axes"]
    band = sl["bands"][0]["identifier"]
    files = files or input_files(recipe_path, recipe)
    if not files:
        raise SystemExit("no input files: the recipe has no input.paths; "
                         "pass --file")

    bound = {n: a for n, a in axes.items()
             if str(a.get("dataBound", True)).lower() != "false"}
    var_of = {n: axis_variable(n, a) for n, a in axes.items()}
    ys = [n for n in bound
          if n.lower() in Y_NAMES or var_of[n].lower() in Y_NAMES]
    xs = [n for n in bound
          if n.lower() in X_NAMES or var_of[n].lower() in X_NAMES]

    errors, warnings = [], []
    orders = [a.get("gridOrder") for a in axes.values()]
    dupes = sorted({o for o in orders if orders.count(o) > 1 and o is not None})
    if dupes:
        errors.append("%s: gridOrder used by more than one axis: %s"
                      % (recipe_path, dupes))

    for f in files:
        if not os.path.exists(f):
            errors.append("%s: no such file" % f)
            continue
        try:
            header = ncdump(["-h", f])
        except subprocess.CalledProcessError as e:
            errors.append("%s: ncdump failed: %s" % (f, e.stderr.strip()))
            continue
        dims = band_dims(header, band)
        if dims is None:
            errors.append("%s: band variable %r not found" % (f, band))
            continue
        sig = "%s(%s)" % (band, ", ".join(dims))

        # 2. gridOrder vs ncdump dimension order
        unmapped = [n for n in bound if var_of[n] not in dims]
        for n in unmapped:
            errors.append("%s: axis %s reads variable %r, which is not a "
                          "dimension of %s" % (f, n, var_of[n], sig))
        covered = {var_of[n] for n in bound}
        for d in dims:
            if d not in covered:
                errors.append("%s: dimension %r of %s has no axis in the "
                              "recipe" % (f, d, band))
        if not unmapped:
            if len(bound) == len(axes):
                for n, a in axes.items():
                    want = dims.index(var_of[n])
                    if a.get("gridOrder") != want:
                        errors.append(
                            "%s: axis %s: gridOrder %s, but %s is dimension %d "
                            "in %s" % (f, n, a.get("gridOrder"), var_of[n],
                                       want, sig))
            else:
                by_order = sorted(bound, key=lambda n: (
                    bound[n].get("gridOrder") is None,
                    bound[n].get("gridOrder") or 0))
                if [var_of[n] for n in by_order] != [d for d in dims
                                                     if d in covered]:
                    errors.append(
                        "%s: the file's axes sorted by gridOrder are %s, but "
                        "the file stores %s" % (
                            f, [var_of[n] for n in by_order], sig))

        # 1. Y must decrease when its resolution comes from the file
        for y in ys:
            if "${netcdf:variable:" not in str(axes[y].get("resolution", "")):
                continue
            if var_of[y] not in dims:
                continue
            vals = coord_values(f, var_of[y])
            if len(vals) == 2 and vals[1] > vals[0]:
                errors.append(
                    "%s: %s increases (%g, %g, ...); rasdaman needs it north to "
                    "south (negative resolution), or wcst_import fails with "
                    "\"Geo resolution for axis '%s' must be negative\". Fix a "
                    "copy: ds.sortby('%s', ascending=False) or ncpdq -a -%s"
                    % (f, var_of[y], vals[0], vals[1], y, var_of[y],
                       var_of[y]))

        # 3. X before Y
        if xs and ys and var_of[xs[0]] in dims and var_of[ys[0]] in dims:
            if dims.index(var_of[xs[0]]) > dims.index(var_of[ys[0]]):
                warnings.append(
                    "%s: %s is stored before %s (%s); SNAP coverages store X "
                    "first (Y-first coverages return transposed GeoTIFFs)"
                    % (f, var_of[ys[0]], var_of[xs[0]], sig))

        # 4. access on the server
        if not skip_access:
            errors += access_problems(f)

    return errors, warnings, files


# --------------------------------------------------------------------------
# self-test
# --------------------------------------------------------------------------

CDL = """netcdf t {
dimensions:
    stat = 2 ; %(d1)s = %(n1)d ; %(d2)s = %(n2)d ;
variables:
    int stat(stat) ;
    double lat(lat) ;
    double lon(lon) ;
    float t2_min(stat, %(d1)s, %(d2)s) ;
data:
    stat = 0, 1 ;
    lat = %(lat)s ;
    lon = -110, -109.75, -109.5 ;
}
"""


def _nc(tmp, name, lat_first, lat):
    if lat_first:
        dims = dict(d1="lat", n1=len(lat), d2="lon", n2=3)
    else:
        dims = dict(d1="lon", n1=3, d2="lat", n2=len(lat))
    cdl = os.path.join(tmp, name + ".cdl")
    nc = os.path.join(tmp, name + ".nc")
    with open(cdl, "w") as fh:
        fh.write(CDL % dict(dims, lat=", ".join(str(v) for v in lat)))
    subprocess.run(["ncgen", "-o", nc, cdl], check=True)
    return nc


def _recipe(tmp, name, axes, paths):
    r = {"input": {"coverage_id": name, "paths": paths},
         "recipe": {"name": "general_coverage", "options": {"coverage": {
             "slicer": {"type": "netcdf",
                        "bands": [{"name": "t2_min", "identifier": "t2_min"}],
                        "axes": axes}}}}}
    p = os.path.join(tmp, name + ".json")
    with open(p, "w") as fh:
        json.dump(r, fh)
    return p


def _ax(var, order, **kw):
    a = {"min": "${netcdf:variable:%s:min}" % var,
         "max": "${netcdf:variable:%s:max}" % var,
         "resolution": "${netcdf:variable:%s:resolution}" % var,
         "gridOrder": order}
    a.update(kw)
    return a


def self_test():
    if not (shutil.which("ncgen") and shutil.which("ncdump")):
        print("self-test needs ncgen and ncdump on PATH")
        return 1
    tmp = tempfile.mkdtemp(prefix="preingest_selftest_")
    try:
        old = _nc(tmp, "old", True, [64.5, 64.75])          # lat up, lat first
        new = _nc(tmp, "new", False, [64.75, 64.5])         # lon first, lat down
        stat_ax = {"min": 0, "max": 1, "gridOrder": 0,
                   "directPositions": "${netcdf:variable:stat}"}

        # The old AZCOT layout: both problems.
        r = _recipe(tmp, "old", {"stat": stat_ax, "lat": _ax("lat", 1),
                                 "lon": _ax("lon", 2)}, ["old.nc"])
        e, w, files = check(r, skip_access=True)
        assert files == [old], files
        assert len(e) == 1 and "lat increases (64.5, 64.75" in e[0], e
        assert len(w) == 1 and "lat is stored before lon" in w[0], w

        # The rebuilt layout: clean. Axis names differ from the variables.
        r = _recipe(tmp, "new", {"stat": stat_ax, "Long": _ax("lon", 1),
                                 "Lat": _ax("lat", 2)}, ["*new.nc"])
        assert check(r, skip_access=True) == ([], [], [new])

        # gridOrder swapped.
        r = _recipe(tmp, "swap", {"stat": stat_ax, "lon": _ax("lon", 2),
                                  "lat": _ax("lat", 1)}, [new])
        e, w, _ = check(r, skip_access=True)
        assert len(e) == 2 and all("gridOrder" in x for x in e), e

        # A date from the filename (dataBound false) shifts every gridOrder.
        ansi = {"min": "datetime('2026-01-01')", "gridOrder": 0,
                "dataBound": False, "irregular": True}
        r = _recipe(tmp, "ansi", {"ansi": ansi, "stat": dict(stat_ax,
                                  gridOrder=1), "lon": _ax("lon", 2),
                                  "lat": _ax("lat", 3)}, [new])
        assert check(r, skip_access=True) == ([], [], [new])
        r = _recipe(tmp, "ansi_bad", {"ansi": ansi, "stat": dict(stat_ax,
                                      gridOrder=1), "lon": _ax("lon", 3),
                                      "lat": _ax("lat", 2)}, [new])
        e, _, _ = check(r, skip_access=True)
        assert len(e) == 1 and "sorted by gridOrder" in e[0], e

        # A literal resolution is not checked for order.
        r = _recipe(tmp, "literal", {"stat": stat_ax,
                                     "lat": _ax("lat", 1, resolution=-0.25),
                                     "lon": _ax("lon", 2)}, [old])
        e, w, _ = check(r, skip_access=True)
        assert e == [] and len(w) == 1, (e, w)

        # Missing file, missing band dimension.
        r = _recipe(tmp, "missing", {"stat": stat_ax}, ["nope.nc"])
        e, _, _ = check(r, skip_access=True)
        assert e == [os.path.join(tmp, "nope.nc") + ": no such file"], e

        # Access: an owner-only folder is reported; a 755/644 tree is not.
        if os.geteuid() != 0:
            private = os.path.join(tmp, "private")
            public = os.path.join(tmp, "public")
            for d, dmode, fmode in ((private, 0o700, 0o600),
                                    (public, 0o755, 0o644)):
                os.mkdir(d)
                f = os.path.join(d, "x.nc")
                shutil.copy(new, f)
                os.chmod(f, fmode)
                os.chmod(d, dmode)
            p = access_problems(os.path.join(private, "x.nc"))
            assert any(x.startswith(private + "/: not enterable") for x in p), p
            assert any("x.nc: not readable" in x for x in p), p
            p = access_problems(os.path.join(public, "x.nc"))
            assert not any(x.startswith(public) for x in p), p
            os.chmod(private, 0o700)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("self-test passed")
    return 0


# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[1],
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("recipe", nargs="?", help="wcst_import recipe (JSON)")
    ap.add_argument("--file", action="append",
                    help="check this file instead of the recipe's input.paths "
                         "(repeatable)")
    ap.add_argument("--skip-access", action="store_true",
                    help="skip check 4, e.g. on a local copy")
    ap.add_argument("--self-test", action="store_true",
                    help="run offline checks (needs ncgen) and exit")
    args = ap.parse_args()

    if args.self_test:
        return self_test()
    if not args.recipe:
        ap.error("a recipe is required")
    if not shutil.which("ncdump"):
        sys.exit("ncdump not found on PATH")

    errors, warnings, files = check(args.recipe, args.file, args.skip_access)
    for w in warnings:
        print("WARNING:", w)
    for e in errors:
        print("ERROR:", e)
    if not errors and not warnings:
        print("OK:", ", ".join(files))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
