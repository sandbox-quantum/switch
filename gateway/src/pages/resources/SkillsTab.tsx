import { Upload } from "lucide-react";
import { Box, Button, Chip, Link as MuiLink, Stack, Typography } from "@mui/material";
import { useMemo } from "react";
import { Link as RouterLink, useNavigate } from "react-router";
import DataTable, { type TableColumn, TableEmptyState } from "../../components/DataTable";
import { type SkillSummary, loadSkills } from "../../data/api";
import { MONO_SX, formatDateTime } from "../../theme/format";
import { useLoad } from "../workspace/useLoad";
import { ListBody, countColumn, descriptionColumn, useRefetchOnRefresh } from "./resourceList";

interface Props {
  refreshKey: number;
  onImport?: () => void;
}

const NOUN = { one: "skill", other: "skills" };

const skillPath = (skill: { id: string }) => `/resources/skills/${skill.id}`;

const SEARCH = {
  label: "Search skills by title, short name, or description",
  text: (row: SkillSummary) => `${row.title} ${row.slug} ${row.description}`,
};

export default function SkillsTab({ refreshKey, onImport }: Props) {
  const navigate = useNavigate();
  const { data, error, loading, refetch } = useLoad(loadSkills);
  useRefetchOnRefresh(refreshKey, refetch);
  const rows = useMemo(() => data ?? [], [data]);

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
                to={skillPath(row)}
                underline="hover"
                color="inherit"
                sx={{ fontWeight: 500 }}
                onClick={(e) => e.stopPropagation()}
              >
                {row.title}
              </MuiLink>
              {row.delivery_warning && (
                <Chip
                  label="Header error"
                  size="small"
                  color="warning"
                  variant="outlined"
                  sx={{ height: 18, fontSize: "0.68rem" }}
                />
              )}
            </Stack>
            <Typography variant="caption" sx={{ ...MONO_SX, color: "text.secondary", display: "block" }}>
              {row.slug}
            </Typography>
          </Box>
        ),
      },
      descriptionColumn(),
      countColumn("attached_agents_count", "Agents", 90),
      {
        field: "updated_at",
        headerName: "Updated",
        width: 190,
        type: "date",
        valueGetter: (value) => (value ? new Date(value as string) : null),
        valueFormatter: (value) => formatDateTime(value as Date | null),
      },
    ],
    [],
  );

  return (
    <Box sx={{ display: "flex", flexDirection: "column", flexGrow: 1, minHeight: 0 }}>
      <ListBody what="skills" loaded={data !== null} error={error} loading={loading} onRetry={refetch}>
        <DataTable
          rows={rows}
          columns={columns}
          fillHeight
          noun={NOUN}
          search={SEARCH}
          initialSort={{ field: "updated_at", sort: "desc" }}
          emptyState={
            <TableEmptyState title="No skills yet">
              Write a private skill here and attach it to any of your managed agents.
              {onImport && (
                <Box component="span" sx={{ display: "block", mt: 1.5 }}>
                  <Button
                    size="small"
                    variant="outlined"
                    startIcon={<Upload size="1em" />}
                    onClick={onImport}
                  >
                    Import skill
                  </Button>
                </Box>
              )}
            </TableEmptyState>
          }
          onRowClick={(params) => navigate(skillPath(params.row))}
          sx={{ "& .MuiDataGrid-row": { cursor: "pointer" } }}
        />
      </ListBody>
    </Box>
  );
}
