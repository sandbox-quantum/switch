import { Search, Upload } from "lucide-react";
import {
  Alert,
  Box,
  Button,
  Chip,
  InputAdornment,
  Link as MuiLink,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useEffect, useMemo, useState } from "react";
import { Link as RouterLink, useLocation, useNavigate } from "react-router";
import SuccessSnackbar from "../../components/SuccessSnackbar";
import DataTable, { type FilterOption, type TableColumn, TableEmptyState } from "../../components/DataTable";
import type { SkillSummary } from "@switch-console/switch-client/contracts/skills";
import { skillsClient } from "../../data/clients";
import { MONO_SX, formatDateTime } from "../../theme/format";
import { useLoad } from "../workspace/useLoad";
import { ListBody, descriptionColumn, useRefetchOnRefresh } from "./resourceList";
import { useAuth } from "../../data/AuthContext";
import {
  HIDDEN_GROUP_HEADING,
  HIDDEN_GROUP_TEXT,
  SHARING_OFF_LINE,
  type SkillPageState,
  canEdit,
  isShared,
  ownerAndUpdated,
  skillOwnerName,
  skillPath,
  skillRowText,
  yourAgentsText,
} from "./skillSharing";
import {
  RemovalNoticeLines,
  SharingLoadErrors,
  KeptChip,
  SkillAccessChip,
  useNarrow,
  useSkillSharingState,
} from "./skillSharingParts";

interface Props {
  refreshKey: number;
  onImport?: () => void;
}

const NOUN = { one: "skill", other: "skills" };

/** Whose a skill is, as its row says it: the viewer's own are "You". */
// A kept copy is the viewer's row, but whose skill it was is what to show.
const ownerLabel = (skill: SkillSummary) =>
  skill.kept ? skillOwnerName(skill.kept) : canEdit(skill) ? "You" : skillOwnerName(skill);

/** The Access cell: a kept copy says it no longer gets updates. */
function AccessCell({ row }: { row: SkillSummary }) {
  return row.kept ? <KeptChip /> : <SkillAccessChip shared={isShared(row)} />;
}
const accessValue = (row: SkillSummary) => (row.kept ? "kept" : isShared(row) ? "shared" : "private");

const SEARCH = {
  label: "Search skills by title, short name, description or owner",
  text: (row: SkillSummary) => `${row.title} ${row.slug} ${row.description} ${ownerLabel(row)}`,
};

const SELECT_FILTERS = [
  { field: "owner_name", label: "Owner", allLabel: "All owners" },
  { field: "access", label: "Access", allLabel: "Any access" },
];

/** The viewer's own skills, the copies they keep, and every skill someone shares with the workspace. */
const loadAll = () => skillsClient.list("all", true);

/** Whose skill a row files under: a kept copy under its original owner, as
 * its "From …" says, and everything else under its owner. */
const ownerKey = (row: SkillSummary) =>
  row.kept ? (row.kept.owner_id ?? "former-member") : row.owner_id;

/** Each owner the rows hold, by `ownerKey`, the viewer first. */
function ownerOptions(rows: readonly SkillSummary[]): FilterOption[] {
  const owners = new Map<string, { label: string; mine: boolean }>();
  for (const row of rows) owners.set(ownerKey(row), { label: ownerLabel(row), mine: !row.kept && canEdit(row) });
  return [...owners.entries()]
    .sort(([, a], [, b]) => Number(b.mine) - Number(a.mine) || a.label.localeCompare(b.label))
    .map(([value, { label }]) => ({ value, label }));
}

function HeaderErrorChip() {
  return (
    <Chip
      label="Header error"
      size="small"
      color="warning"
      variant="outlined"
      sx={{ height: 18, fontSize: "0.68rem" }}
    />
  );
}

function EmptyState({ onImport }: { onImport?: () => void }) {
  return (
    <TableEmptyState title="No skills yet">
      Write a skill here and attach it to any of your managed agents, or share one with the workspace.
      {onImport && (
        <Box component="span" sx={{ display: "block", mt: 1.5 }}>
          <Button size="small" variant="outlined" startIcon={<Upload size="1em" />} onClick={onImport}>
            Import skill
          </Button>
        </Box>
      )}
    </TableEmptyState>
  );
}

/**
 * The list on a narrow screen, where the grid's columns don't fit: one row
 * per skill, each a link, under a search and the owner filter.
 */
function SkillRows({ rows, onImport }: { rows: SkillSummary[]; onImport?: () => void }) {
  const [query, setQuery] = useState("");
  const [pickedOwner, setOwner] = useState("");
  const owners = useMemo(() => ownerOptions(rows), [rows]);
  // An owner whose last skill left the list on a refresh can't stay picked:
  // the list would be empty under a filter that names nobody.
  const owner = owners.some((option) => option.value === pickedOwner) ? pickedOwner : "";
  useEffect(() => {
    if (owner !== pickedOwner) setOwner("");
  }, [owner, pickedOwner]);
  const needle = query.trim().toLocaleLowerCase();
  const shown = rows
    .filter((row) => !owner || ownerKey(row) === owner)
    .filter((row) => !needle || SEARCH.text(row).toLocaleLowerCase().includes(needle))
    .sort((a, b) => b.updated_at.localeCompare(a.updated_at));

  if (rows.length === 0) {
    return (
      <Box sx={{ display: "flex", justifyContent: "center", textAlign: "center", py: 6 }}>
        <EmptyState onImport={onImport} />
      </Box>
    );
  }
  return (
    <Stack spacing={1.5}>
      {/* The owner filter goes under the search: side by side, neither has room. */}
      <Stack spacing={1}>
        <TextField
          size="small"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder="Search skills"
          slotProps={{
            htmlInput: { "aria-label": SEARCH.label },
            input: {
              startAdornment: (
                <InputAdornment position="start">
                  <Search size={16} />
                </InputAdornment>
              ),
            },
          }}
          fullWidth
        />
        <TextField
          select
          size="small"
          value={owner}
          onChange={(event) => setOwner(event.target.value)}
          fullWidth
          slotProps={{
            select: {
              displayEmpty: true,
              SelectDisplayProps: { "aria-label": "Owner", "aria-labelledby": undefined },
            },
          }}
        >
          <MenuItem value="">All owners</MenuItem>
          {owners.map((option) => (
            <MenuItem key={option.value} value={option.value}>
              {option.label}
            </MenuItem>
          ))}
        </TextField>
      </Stack>
      {shown.length === 0 ? (
        <Typography variant="body2" sx={{ color: "text.secondary", textAlign: "center", py: 4 }}>
          No skills match.
        </Typography>
      ) : (
        <Stack
          component="ul"
          aria-label="Skills"
          divider={<Box component="li" aria-hidden sx={{ borderBottom: 1, borderColor: "divider", listStyle: "none" }} />}
          sx={{ m: 0, p: 0, border: 1, borderColor: "divider", borderRadius: "12px", overflow: "hidden" }}
        >
          {shown.map((row) => (
            <Box component="li" key={row.id} sx={{ listStyle: "none" }}>
              <MuiLink
                component={RouterLink}
                to={skillPath(row.id)}
                underline="none"
                color="inherit"
                sx={{ display: "block", px: 2, py: 1.25, "&:hover": { bgcolor: "action.hover" } }}
              >
                <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
                  <Typography variant="body2" noWrap sx={{ fontWeight: 500, minWidth: 0 }}>
                    {row.title}
                  </Typography>
                  <AccessCell row={row} />
                  {row.delivery_warning && <HeaderErrorChip />}
                </Stack>
                <Typography variant="caption" sx={{ color: "text.secondary", display: "block", mt: 0.25 }}>
                  {skillRowText(row)}
                </Typography>
              </MuiLink>
            </Box>
          ))}
        </Stack>
      )}
    </Stack>
  );
}

const loadHidden = () => skillsClient.list("hidden", false);

/** For a workspace admin while sharing is off: the skills other people share
 * that the switch hides, view-only, each leading to its page to remove it. */
function HiddenSkills({ refreshKey }: { refreshKey: number }) {
  const { data, error, refetch } = useLoad(loadHidden);
  useRefetchOnRefresh(refreshKey, refetch);
  if (error !== null)
    return (
      <Alert
        severity="error"
        action={
          <Button color="inherit" size="small" onClick={() => void refetch()}>
            Retry
          </Button>
        }
      >
        Couldn't load the skills sharing off hides: {error}
      </Alert>
    );
  if (!data || data.length === 0) return null;
  return (
    <Stack spacing={1} component="section" aria-label={HIDDEN_GROUP_HEADING}>
      <Typography variant="subtitle1" component="h3">
        {HIDDEN_GROUP_HEADING}
      </Typography>
      <Typography variant="body2" sx={{ color: "text.secondary" }}>
        {HIDDEN_GROUP_TEXT}
      </Typography>
      <Stack
        component="ul"
        divider={<Box component="li" aria-hidden sx={{ borderBottom: 1, borderColor: "divider", listStyle: "none" }} />}
        sx={{ m: 0, p: 0, border: 1, borderColor: "divider", borderRadius: "12px", overflow: "hidden" }}
      >
        {data.map((row) => (
          <Box component="li" key={row.id} sx={{ listStyle: "none" }}>
            <MuiLink
              component={RouterLink}
              to={skillPath(row.id)}
              underline="none"
              color="inherit"
              sx={{ display: "block", px: 2, py: 1.25, "&:hover": { bgcolor: "action.hover" } }}
            >
              <Typography variant="body2" sx={{ fontWeight: 500 }}>
                {row.title}
              </Typography>
              <Typography variant="caption" sx={{ color: "text.secondary", display: "block" }}>
                {/* On nobody's agent while sharing is off, so no agent count. */}
                {ownerAndUpdated(row)}
              </Typography>
            </MuiLink>
          </Box>
        ))}
      </Stack>
    </Stack>
  );
}

export default function SkillsTab({ refreshKey, onImport }: Props) {
  const navigate = useNavigate();
  const { data, error, loading, refetch } = useLoad(loadAll);
  useRefetchOnRefresh(refreshKey, refetch);
  const rows = useMemo(() => data ?? [], [data]);
  const narrow = useNarrow();
  const admin = useAuth().capabilities.administersWorkspace;
  const { sharingOff, settingError, notices, noticesError, dismissError, dismiss, retryDismiss, reload } =
    useSkillSharingState();
  // The page's refresh reads the switch and the notices again too.
  useRefetchOnRefresh(refreshKey, reload);
  // What a skill's page said on leaving it, such as after a removal: said
  // once, then forgotten, so a reload or a step back doesn't say it again.
  const location = useLocation();
  const pageState = location.state as SkillPageState | null;
  const [notice, setNotice] = useState<string | null>(null);
  const arrivedWith = pageState?.notice;
  useEffect(() => {
    if (!arrivedWith) return;
    setNotice(arrivedWith);
    navigate(location.pathname + location.search, {
      replace: true,
      state: { ...pageState, notice: undefined },
    });
    // Only a new notice matters; the rest is read as it stands then.
  }, [arrivedWith]);

  const columns = useMemo<TableColumn<SkillSummary>[]>(
    () => [
      {
        field: "title",
        headerName: "Skill",
        flex: 1.2,
        minWidth: 200,
        renderCell: ({ row }) => (
          <Box sx={{ display: "flex", flexDirection: "column", justifyContent: "center", height: "100%", lineHeight: 1.3 }}>
            <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
              <MuiLink
                component={RouterLink}
                to={skillPath(row.id)}
                underline="hover"
                color="inherit"
                sx={{ fontWeight: 500 }}
                onClick={(e) => e.stopPropagation()}
              >
                {row.title}
              </MuiLink>
              {row.delivery_warning && <HeaderErrorChip />}
            </Stack>
            <Typography variant="caption" sx={{ ...MONO_SX, color: "text.secondary", display: "block" }}>
              {row.slug}
            </Typography>
          </Box>
        ),
      },
      descriptionColumn(),
      {
        field: "access",
        headerName: "Access",
        width: 200,
        valueGetter: (_value, row) => (row.kept ? "No longer updated" : isShared(row) ? "Shared" : "Private"),
        filter: {
          value: accessValue,
          options: [
            ...(rows.some((row) => accessValue(row) === "private") ? [{ value: "private", label: "Private" }] : []),
            ...(rows.some((row) => accessValue(row) === "shared") ? [{ value: "shared", label: "Shared" }] : []),
            ...(rows.some((row) => row.kept) ? [{ value: "kept", label: "No longer updated" }] : []),
          ],
        },
        renderCell: ({ row }) => <AccessCell row={row} />,
      },
      {
        field: "owner_name",
        headerName: "Owner",
        width: 160,
        valueGetter: (_value, row) => ownerLabel(row),
        filter: { value: ownerKey, options: ownerOptions(rows) },
        renderCell: ({ row }) => (
          <Box component="span" title={ownerLabel(row)} sx={{ overflow: "hidden", textOverflow: "ellipsis" }}>
            {ownerLabel(row)}
          </Box>
        ),
      },
      {
        field: "attached_agents_count",
        headerName: "Your agents",
        width: 150,
        type: "number",
        align: "left",
        headerAlign: "left",
        // Sorted by the viewer's own count; other people's follow it for a skill they share.
        renderCell: ({ row }) => yourAgentsText(row),
      },
      {
        field: "updated_at",
        headerName: "Updated",
        width: 190,
        type: "date",
        valueGetter: (value) => (value ? new Date(value as string) : null),
        valueFormatter: (value) => formatDateTime(value as Date | null),
      },
    ],
    [rows],
  );

  return (
    <Box sx={{ display: "flex", flexDirection: "column", flexGrow: 1, minHeight: 0, gap: 2 }}>
      <SharingLoadErrors
        settingError={settingError}
        noticesError={noticesError}
        dismissError={dismissError}
        onRetry={reload}
        onRetryDismiss={retryDismiss}
      />
      <RemovalNoticeLines notices={notices} onDismiss={dismiss} />
      {sharingOff && <Alert severity="info">{SHARING_OFF_LINE}</Alert>}
      {admin && sharingOff && <HiddenSkills refreshKey={refreshKey} />}
      <ListBody what="skills" loaded={data !== null} error={error} loading={loading} onRetry={refetch}>
        {narrow ? (
          <SkillRows rows={rows} onImport={onImport} />
        ) : (
          <DataTable
            rows={rows}
            columns={columns}
            fillHeight
            noun={NOUN}
            search={SEARCH}
            selectFilters={SELECT_FILTERS}
            initialSort={{ field: "updated_at", sort: "desc" }}
            emptyState={<EmptyState onImport={onImport} />}
            onRowClick={(params) => navigate(skillPath(params.row.id))}
            sx={{ "& .MuiDataGrid-row": { cursor: "pointer" } }}
          />
        )}
      </ListBody>
      <SuccessSnackbar message={notice} onClose={() => setNotice(null)} />
    </Box>
  );
}
