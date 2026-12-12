import { Box, Link as MuiLink, Typography } from "@mui/material";
import { useMemo } from "react";
import { Link as RouterLink, useNavigate } from "react-router";
import { useAuth } from "../../data/AuthContext";
import DataTable, { type TableColumn, TableEmptyState } from "../../components/DataTable";
import { type SkillSummary, loadSkills } from "../../data/api";
import { MONO_SX, formatDateTime } from "../../theme/format";
import { useLoad } from "../workspace/useLoad";
import { ListBody, countColumn, descriptionColumn, useRefetchOnRefresh } from "./resourceList";
import { serverSupportsSkillsRev18 } from "./skillFiles";
import { formatWebTableUsage } from "./skillUsageFormat";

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
  const { session } = useAuth();
  const canShowUsage = serverSupportsSkillsRev18(session);
  const { data, error, loading, refetch } = useLoad(loadSkills);
  useRefetchOnRefresh(refreshKey, refetch);
  const rows = useMemo(() => data ?? [], [data]);
  const showUsageColumn =
    canShowUsage && (rows.length === 0 || rows.some((r) => typeof r.usage_30d_count === "number"));

  const columns = useMemo<TableColumn<SkillSummary>[]>(
    () => [
      {
        field: "title",
        headerName: "Skill",
        flex: 1.2,
        minWidth: 200,
        renderCell: ({ row }) => (
          <Box sx={{ display: "flex", flexDirection: "column", justifyContent: "center", height: "100%", lineHeight: 1.3 }}>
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
            <Typography variant="caption" sx={{ ...MONO_SX, color: "text.secondary", display: "block" }}>
              {row.slug}
            </Typography>
          </Box>
        ),
      },
      descriptionColumn(),
      countColumn("attached_agents_count", "Agents", 90),
      ...(showUsageColumn
        ? [
            {
              field: "usage_30d_count",
              headerName: "Used, 30 days",
              width: 190,
              type: "number" as const,
              valueGetter: (_value: unknown, row: SkillSummary) =>
                typeof row.usage_30d_count === "number" ? row.usage_30d_count : null,
              renderCell: ({ row }: { row: SkillSummary }) => {
                if (typeof row.usage_30d_count !== "number") return null;
                const usage = formatWebTableUsage(
                  row.usage_30d_count,
                  row.last_used_at,
                  row.created_at,
                  undefined,
                  row.usage_counted_since,
                  row.has_untracked_agents,
                );
                return (
                  <Typography
                    variant="body2"
                    noWrap
                    title={usage.title ?? usage.text}
                    sx={{
                      minWidth: 0,
                      width: "100%",
                      color:
                        usage.tone === "amber"
                          ? "warning.main"
                          : usage.tone === "muted"
                            ? "text.secondary"
                            : "text.primary",
                    }}
                  >
                    {usage.text}
                  </Typography>
                );
              },
            },
          ]
        : []),
      {
        field: "updated_at",
        headerName: "Updated",
        width: 190,
        type: "date",
        valueGetter: (value) => (value ? new Date(value as string) : null),
        valueFormatter: (value) => formatDateTime(value as Date | null),
      },
    ],
    [showUsageColumn],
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
