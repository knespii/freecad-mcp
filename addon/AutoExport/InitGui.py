# Export STL + STEP to ~/Documents/3D prints on every save (see autoexport.py).
# Set FREECAD_AUTOEXPORT=0 to disable.
import os

if os.environ.get("FREECAD_AUTOEXPORT", "1") != "0":
    import autoexport

    autoexport.install()
