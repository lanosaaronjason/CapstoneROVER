# IronScout setup notes

## Detection model

**Deployed:** `best.pt` = `combined_v3_best.pt`, a YOLO11n body-part model.

**Classes (7):** animal, arm, foot, hand, head, leg, torso.

There is no "person" class. `server/part_grouping.py` decides what the operator sees:

| Seen in the frame | Reported as | Colour |
|---|---|---|
| 2 or more *different* part types close together | `person` | green |
| Parts of only one type (a lone hand, or two hands) | that part's name, e.g. `hand` | yellow |
| An animal | `animal` (never counted toward a person) | orange |

"Close together" means part boxes touch after each is grown by 25% of its longer side (`PROXIMITY_MARGIN` in `part_grouping.py`). Confidence threshold: 0.25 for this model (`YOLO_CONF_PARTS` in `server/yolo.py`).

The server picks the mode from the model's own class names at startup. Swapping models is a file copy plus a server restart; no code change.

### Try the model without the rover

Run from `IronScout/`:

```bash
python tools/test_model.py --source photo.jpg            # one image
python tools/test_model.py --source some_folder/         # every image in a folder
python tools/test_model.py --source photo.jpg --conf 0.3 # other threshold
python tools/test_model.py --source photo.jpg --model best_person_old.pt
python tools/test_model.py --benchmark 100               # speed on a 640x480 frame
```

It uses the same pipeline as a live mission. Annotated images are saved to `runs/test_model/`. For each image it prints each result (label, category, confidence, and the parts a person was built from) and the inference time.

### Roll back to the old person model

Stop the server, then from `IronScout/`:

```bash
copy best_person_old.pt best.pt      # Windows  (cp on macOS/Linux)
```

Start `python app.py` again. The log should say `best.pt loaded — person model`. `combined_v3_best.pt` is kept, so copying it back over `best.pt` re-deploys the body-part model.

### Offline

`server/yolo.py` sets `YOLO_OFFLINE=true` before importing ultralytics. This stops its online check, usage analytics and pip auto-updates, so loading and inference make no network calls. `best.pt` must exist: if it is missing, ultralytics tries to download a file by that name from GitHub, and detection stays off.
