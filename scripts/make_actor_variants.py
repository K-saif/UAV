"""Make 4 visually different copies of the Gazebo walking actor.

Sets exact colours inside each walk.dae and gives every actor its own material names.
The PNGs in thumbnails/ are only previews, so they are left alone.

Run:  python3 make_actor_variants.py
Then: export GZ_SIM_RESOURCE_PATH=$GZ_SIM_RESOURCE_PATH:$HOME/gz_models   (in the terminal that runs `make`)
"""
import glob, os, re, shutil, sys

CACHE = os.path.expanduser("~/.gz/fuel/fuel.gazebosim.org/mingfei/models/actor/*/meshes/walk.dae")
OUT = os.path.expanduser("~/gz_models")

# (red, green, blue), each 0 to 1. Edit these to change how an actor looks.
SKIN = (0.80, 0.60, 0.45)
CREAM = (0.90, 0.72, 0.55)
COLORS = {
    "actor_target": {"skin-mat": CREAM, "sweater-green": (0.16, 0.08, 0.04), "jeans-blue": (0.02, 0.03, 0.14)},
    "actor_2":      {"skin-mat": SKIN,  "sweater-green": (0.70, 0.03, 0.03), "jeans-blue": (0.25, 0.25, 0.25)},
    "actor_3":      {"skin-mat": SKIN,  "sweater-green": (0.85, 0.65, 0.02), "jeans-blue": (0.02, 0.02, 0.02)},
    "actor_4":      {"skin-mat": SKIN,  "sweater-green": (0.80, 0.80, 0.80), "jeans-blue": (0.05, 0.30, 0.08)},
}

found = sorted(glob.glob(CACHE), key=os.path.getmtime)
if not found:
    sys.exit(f"No cached actor found at {CACHE}")
src = os.path.dirname(os.path.dirname(found[-1]))
print("source model:", src)

for actor, colors in COLORS.items():
    dst = os.path.join(OUT, actor)
    shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(src, dst)
    path = os.path.join(dst, "meshes", "walk.dae")
    text = open(path, encoding="utf-8").read()

    # 1. set the colours
    for part, (r, g, b) in colors.items():
        effect = re.search(rf'<effect id="{part}-effect".*?</effect>', text, re.S)
        if not effect:
            sys.exit(f"{actor}: no effect called {part}-effect in {path}")
        new, count = re.subn(r"(<(?:diffuse|ambient)>\s*<color[^>]*>)[^<]+(</color>)",
                             rf"\g<1>{r} {g} {b} 1\g<2>", effect.group(0))
        if count == 0:
            sys.exit(f"{actor}: no colour found inside {part}-effect")
        text = text.replace(effect.group(0), new)

    # 2. make material and effect names unique to this actor, including every reference to them
    names = re.findall(r'<(?:material|effect) id="([^"]+)"', text)
    for name in names:
        text = re.sub(rf'(["#]){re.escape(name)}(?=")', rf"\g<1>{actor}-{name}", text)

    open(path, "w", encoding="utf-8").write(text)
    print(f"{actor}: set {len(colors)} colours, renamed {len(names)} materials/effects")