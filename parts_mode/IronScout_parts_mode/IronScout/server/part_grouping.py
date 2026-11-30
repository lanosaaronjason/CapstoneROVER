"""
part_grouping.py — Turn raw YOLO detections into what the operator sees
=======================================================================
The body-part model (tools/parts.yaml) has no "person" class. It finds
parts — arm, foot, hand, head, leg, torso — and animals. This module
decides what to report:

  * Two or more DIFFERENT part types close together  -> "person"
  * Parts of only ONE type close together (e.g. a lone hand, or two
    hands with nothing else visible)                   -> that part name
  * An animal                                          -> "animal", always on
    its own: animals are never counted toward a person

It also accepts the older single-class person model (current best.pt,
whose one class is named "0"), so the server works with either model.

Pure logic, no OpenCV or YOLO imports, so it is unit-testable on any
machine. yolo.py calls group_detections() on every inference cycle.
"""

from __future__ import annotations

PART_CLASSES = frozenset({"arm", "foot", "hand", "head", "leg", "torso"})
ANIMAL_CLASS = "animal"
PERSON_CLASS = "person"

# Two part boxes count as "close" when they touch after each is grown by
# this fraction of its own longer side. Body parts of one person sit right
# next to each other (hand at the end of the arm, head on the torso), so a
# small margin is enough, and it keeps two people a few metres apart from
# being merged into one.
PROXIMITY_MARGIN = 0.25

# Category names stored in VideoFeed.Category and sent to the browser.
CATEGORY_PERSON = "person"
CATEGORY_PART = "part"
CATEGORY_ANIMAL = "animal"


def model_mode(names):
    """Decide how to read a model from its class names.

    names: the model's {id: name} dict.

    Returns (mode, person_ids):
      'parts'  — the body-part model; group with group_detections()
      'person' — a person detector; person_ids are the class ids to keep
      'generic'— anything else; every class is reported under its own name
    """
    lowered = {int(k): str(v).strip().lower() for k, v in dict(names).items()}
    if any(n in PART_CLASSES for n in lowered.values()):
        return "parts", []
    person_ids = [k for k, n in lowered.items() if n == PERSON_CLASS]
    if person_ids:
        return "person", person_ids
    if len(lowered) == 1:
        # Single-class model with no usable name (the Roboflow export that
        # produced the current best.pt names its only class "0"). The only
        # thing it was trained to find is a person.
        return "person", list(lowered)
    return "generic", []


def _grow(box, margin):
    x1, y1, x2, y2 = box
    pad = max(x2 - x1, y2 - y1) * margin
    return (x1 - pad, y1 - pad, x2 + pad, y2 + pad)


def _touch(a, b):
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def _union_box(boxes):
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def group_detections(dets, mode="parts", margin=PROXIMITY_MARGIN):
    """Group raw detections into reportable objects.

    dets : list of (class_name, confidence, (x1, y1, x2, y2)) in pixels.
    mode : from model_mode().

    Returns a list of dicts, highest confidence first:
        {'label': str, 'category': str, 'conf': float,
         'box': (x1, y1, x2, y2), 'parts': [(name, conf, box), ...]}
    """
    groups = []
    parts = []
    for name, conf, box in dets:
        key = str(name).strip().lower()
        if mode == "parts" and key in PART_CLASSES:
            parts.append((key, float(conf), tuple(map(float, box))))
        elif mode == "parts" and key == ANIMAL_CLASS:
            groups.append({"label": ANIMAL_CLASS, "category": CATEGORY_ANIMAL,
                           "conf": float(conf), "box": tuple(map(float, box)),
                           "parts": []})
        elif mode == "person":
            groups.append({"label": PERSON_CLASS, "category": CATEGORY_PERSON,
                           "conf": float(conf), "box": tuple(map(float, box)),
                           "parts": []})
        else:
            groups.append({"label": key, "category": key,
                           "conf": float(conf), "box": tuple(map(float, box)),
                           "parts": []})

    # Union-find over parts that touch after growing.
    parent = list(range(len(parts)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    grown = [_grow(p[2], margin) for p in parts]
    for i in range(len(parts)):
        for j in range(i + 1, len(parts)):
            if _touch(grown[i], grown[j]):
                parent[find(i)] = find(j)

    clusters = {}
    for i, p in enumerate(parts):
        clusters.setdefault(find(i), []).append(p)

    for members in clusters.values():
        kinds = {m[0] for m in members}
        conf = max(m[1] for m in members)
        box = _union_box([m[2] for m in members])
        if len(kinds) >= 2:
            groups.append({"label": PERSON_CLASS, "category": CATEGORY_PERSON,
                           "conf": conf, "box": box, "parts": members})
        else:
            groups.append({"label": next(iter(kinds)), "category": CATEGORY_PART,
                           "conf": conf, "box": box, "parts": members})

    groups.sort(key=lambda g: g["conf"], reverse=True)
    return groups
