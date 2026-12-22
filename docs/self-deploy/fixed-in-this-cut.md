# Fixed in this cut

These are set in Switch's code today and can't be changed by a value yet. Each will become a setting whose default
is today's value. This list is a first pass and will be completed.

| What | Fixed to | Where it's read |
|---|---|---|
| The boxes cluster's home namespace | `switch-hosted` | the box operator, reaper and remover (`HOME_NAMESPACE`) |
| The web proxy's namespace | `egress-proxy` | the egress lists generator and the migration runner |
| The node gate's namespace | `switch-node-gate` | the egress lists generator |
| The drain's room namespace | `switch-drain-room` | the drain |
| The box namespace shape | `agents-box-…` / `agents-user-…` | the box operator, egress lists and admission policies |
| The box node label | `switch.dev/pool=agents` | the box operator's placement |

The chart values for these namespaces exist, but changing them from the defaults isn't supported until the code
reads them.
