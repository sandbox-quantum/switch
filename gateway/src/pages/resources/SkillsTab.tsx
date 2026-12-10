import { Box, Link as MuiLink, Typography } from "@mui/material";
import { useMemo } from "react";
import { Link as RouterLink, useNavigate } from "react-router";
import DataTable, { type TableColumn, TableEmptyState } from "../../components/DataTable";
import { type SkillSummary, loadSkills } from "../../data/api";
import { EM_DASH, MONO_SX, formatDateTime } from "../../theme/format";
import { useLoad } from "../workspace/useLoad";
import { ListBody, countColumn, useRefetchOnRefresh } from "./resourceList";

interface Props {
  refreshKey: number;
}

const NOUN = { one: "skill", other: "skills" };

const skillPath = (skill: { id: string }) => `/resources/skills/${skill.id}`;

const SEARCH = {
  label: "Search skills by title, short name, or description",
  text: (row: SkillSummary) => `${row.title} ${row.slug} ${row.description}`,
};

export default function SkillsTab({ refreshKey }: Props) {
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
          <Box sx={{ py: 0.75, lineHeight: 1.35 }}>
            <MuiLink
              component={RouterLink}
              to={skillPath(row)}
              underline="hover"
              color="inherit"
              fontWeight={500}
              onClick={(e) => e.stopPropagation()}
            >
              {row.title}
            </MuiLink>
            <Typography variant="caption" display="block" color="text.secondary" sx={MONO_SX}>
              {row.slug}
            </Typography>
          </Box>
        ),
      },
      {
        field: "description",
        headerName: "Description",
        flex: 2,
        minWidth: 220,
        renderCell: ({ row }) => (
          <Typography variant="body2" color="text.secondary" noWrap>
            {row.description || EM_DASH}
          </Typography>
        ),
      },
      countColumn("attached_agents_count", "Agents", 90),
      {
        field: "updated_at",
        headerName: "Updated",
        width: 170,
        renderCell: ({ row }) => (
          <Typography variant="body2" color="text.secondary">
            {formatDateTime(row.updated_at)}
          </Typography>
        ),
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
            </TableEmptyState>
          }
          onRowClick={(params) => navigate(skillPath(params.row))}
          sx={{ "& .MuiDataGrid-row": { cursor: "pointer" } }}
        />
      </ListBody>
    </Box>
  );
}
