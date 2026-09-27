# IronScout — Labeling Rules

**Everyone labeling must read this first.** If two people label differently,
the model gets confused and accuracy drops. When in doubt, follow the sheet,
not your gut.

---

## The 5 classes

Use these names exactly. Same spelling, same order, lowercase.

| ID | Name | What it covers |
|----|--------|--------------------------------|
| 0 | torso | chest, back, stomach, hips |
| 1 | arm | shoulder down to the wrist |
| 2 | leg | hip down to the ankle |
| 3 | hand | wrist to fingertips |
| 4 | foot | ankle down, shoe included |

There is **no "person" class.** The software decides that on its own.
Never draw a box around a whole body.

---

## Where each part starts and stops

**They must never overlap.** If your arm box includes the hand, the model
sees the same pixels labeled two ways and learns nothing.

- **arm** stops at the wrist. **hand** starts at the wrist.
- **leg** stops at the ankle. **foot** starts at the ankle.
- **torso** stops at the shoulder joint and the hip joint.

Think of it as cutting at the joint. One box ends where the next begins.

---

## Rules

**1. Box every part you can see, separately.**
A fully visible person gets 5+ boxes: torso, 2 arms, 2 legs, 2 hands, 2 feet.
That is correct. It is not extra work you can skip.

**2. Left and right are the same class.**
Left arm and right arm are both `arm`. Do not split them.

**3. A partial part still counts.**
Only the thigh showing? Still `leg`. Only two fingers? Still `hand`.

**4. Box only what is visible.**
If half the arm is behind a slab, box the visible half only.
Do not guess where the hidden part would be.

**5. If you cannot tell what it is, do not box it.**
A blurry shape that might be an elbow — skip it.
A wrong label is worse than a missing one.

**6. Box it tight.**
The box should touch the edges of the part. No big gaps of background.

**7. Empty rubble gets zero boxes.**
Save the image with nothing on it. These images matter — they teach the
model not to see victims in random debris. Do not delete them.

---

## Hard cases

| Situation | What to do |
|---|---|
| Person wearing a jacket, arm shape unclear | Box the arm anyway if you can see its outline |
| Shoe visible but no ankle | `foot` |
| Hand in a pocket | Skip it. Not visible. |
| Person lying face down, back showing | `torso` |
| Knee only, through a gap | `leg` |
| Two people overlapping | Label each person's parts separately |
| Arm and hand both visible | Two boxes: one `arm`, one `hand`, cut at the wrist |
| Glove on a hand | `hand` |
| Very small, under ~15 pixels | Skip it. Too small to learn from. |

---

## Before you start

- Label 10 images.
- Compare with the other labelers.
- If you disagree on anything, settle it and write the answer on this sheet.
- Then do the rest.

Ten minutes of agreeing now saves a week of re-labeling later.

---

## Quality check at the end

One person reviews everything. Look for:

- Overlapping arm/hand or leg/foot boxes
- Whole-body boxes (should not exist)
- Boxes with lots of background in them
- Missing parts that are clearly visible

Fix them before exporting.