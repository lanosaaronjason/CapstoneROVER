# Parts mode — the small pieces in other files

These are the parts-mode changes outside `server/`. Merge them into your
current files; don't replace whole files.

## 1. `server/web_routes.py` — `/api/mission_logs/<id>`

The detections query must also return `Category`:

```python
detections = conn.execute(
    "SELECT DetectedObject, ConfidenceScore, Timestamp, VideoPath, Category "
    "FROM VideoFeed WHERE Mission_ID=? ORDER BY Timestamp DESC LIMIT 50",
    (mission_id,)
).fetchall()
```

## 2. `templates/monitor.html` — colour per category

Add above the `socket.on('detection_update', ...)` handler:

```javascript
// Colour per detection category (server/part_grouping.py): a person,
// a single body part seen on its own, or an animal.
const DETECTION_COLORS = { person:'#22c55e', part:'#eab308', animal:'#f97316' };
function detectionColor(category){ return DETECTION_COLORS[category] || '#3b82f6'; }
function detectionName(label){
  const s = String(label || 'object');
  return s.charAt(0).toUpperCase() + s.slice(1);
}
```

Replace the `detection_update` handler with:

```javascript
socket.on('detection_update', (d) => {
  if(d.mission_id != MISSION_ID) return;
  const color = detectionColor(d.category);

  const log   = document.getElementById('detectionLog');
  const muted = log.querySelector('.muted');
  if(muted) muted.remove();
  const entry = document.createElement('div');
  entry.className = 'log-entry detection';
  entry.innerHTML =
    `<span class="mono">${escapeHtml(d.timestamp.slice(11,19))}</span> ` +
    `<span class="badge" style="background:${color}22;color:${color};border:1px solid ${color};">${escapeHtml(d.detected_object)}</span> ` +
    `<span class="conf">${(d.confidence*100).toFixed(1)}%</span>`;
  log.prepend(entry);

  document.getElementById('mobDetectionLog').textContent =
    `${d.timestamp.slice(11,19)} ${d.detected_object} ${(d.confidence*100).toFixed(1)}%`;

  [document.getElementById('detectionBanner'), document.getElementById('mobDetectionBanner')].forEach(b => {
    if(!b) return;
    b.style.borderLeft = `3px solid ${color}`;
    b.style.display = 'flex';
    setTimeout(() => { b.style.display = 'none'; }, 3000);
  });
  document.getElementById('detectionText').textContent =
    `${detectionName(d.detected_object)} detected — ${(d.confidence*100).toFixed(1)}%`;
  document.getElementById('mobDetectionText').textContent =
    `${detectionName(d.detected_object)} ${(d.confidence*100).toFixed(1)}%`;

  playBeep();
});
```

In `loadPersistedLogs()`, each saved detection uses the same colour:

```javascript
data.detections.forEach(d => {
  const color = detectionColor(d.Category);
  const e = document.createElement('div');
  e.className = 'log-entry detection';
  e.innerHTML = `<span class="mono">${escapeHtml(d.Timestamp.slice(11,19))}</span> `+
    `<span class="badge" style="background:${color}22;color:${color};border:1px solid ${color};">${escapeHtml(d.DetectedObject)}</span> `+
    (d.ConfidenceScore?`<span class="conf">${(d.ConfidenceScore*100).toFixed(1)}%</span>`:'');
  detLog.appendChild(e);
});
```

## 3. `templates/reports.html`

The screenshot caption shows the real label instead of always "person":

```javascript
${escapeHtml(p.DetectedObject || 'person')} detected at ${escapeHtml(p.Timestamp)}
```

## Decisions already made

| Question | Answer |
|---|---|
| How close is "close together"? | Each part box is grown by 25% of its own longer side. Parts whose grown boxes touch belong together (`PROXIMITY_MARGIN = 0.25`). |
| 2+ parts of the SAME type (two hands) | Still reported as that part (`hand`), not person |
| Animals | Never counted toward a person |
| Colours | person green `#22c55e`, part yellow `#eab308`, animal orange `#f97316`. In the video (BGR): person `(0,220,0)`, part `(0,215,255)`, animal `(0,140,255)` |
| Confidence | 0.25 for the parts model, 0.4 for the old person model |
