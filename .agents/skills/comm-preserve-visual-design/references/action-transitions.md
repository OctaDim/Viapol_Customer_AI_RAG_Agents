# Action and neighboring controls across state changes

Record the actual baseline revision and affected states. For each state record order, visibility and availability of the target action and nearby controls, messages and counters. Describe the intended change and expected behavior of each neighbor. If priority or order is ambiguous, show current and proposed variants with the same state, data and viewport and record the approved choice before the affected edit.

Example: optional attachment step. Baseline neighbor order is count, warning when present, Back, Continue. On the same empty screen show Skip after Continue in the baseline and between Back and Continue in the proposal. Record the selected position.

| Transition | Observable outcome in the proposed layout |
| --- | --- |
| Open empty step | Count 0. Back and Skip available, Continue visible and disabled. |
| Add valid file | Count 1. Skip hidden and unreachable. Back and Continue available in their prior order. |
| Clear | Count 0. Skip returns in the approved position and is usable. Continue disabled. |
| Leave and return | Persisted empty and populated fixtures restore their corresponding order, count, visibility and availability. |

If a warning applies, trigger it and check placement and clearing or persistence across transitions. Verify actual user interaction through comm-verify-browser-ui. Where appearance matters, compare rendered states at agreed viewport sizes.
