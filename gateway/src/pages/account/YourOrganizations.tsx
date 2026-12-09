import { LogOut } from "lucide-react";
import { Alert, Box, Button, CircularProgress, Stack, Typography } from "@mui/material";
import { useCallback, useEffect, useState } from "react";
import { fetchOrganizations, fetchOrganizationsWithoutWorkspace } from "../../data/api";
import { tokenVar } from "../../theme/tokens";
import LeaveOrganizationDialog from "./LeaveOrganizationDialog";

interface Listed {
  id: string;
  name: string;
  /** In it, though in none of its workspaces. */
  withoutWorkspace: boolean;
}

/** Every organization you belong to, each with Leave: those whose
 * workspaces you may enter, and those you're still in after leaving their
 * last workspace. */
async function readOrganizations(): Promise<Listed[]> {
  const [entered, withoutWorkspace] = await Promise.all([
    fetchOrganizations(),
    fetchOrganizationsWithoutWorkspace(),
  ]);
  const listed: Listed[] = entered.map((o) => ({ id: o.id, name: o.name, withoutWorkspace: false }));
  for (const o of withoutWorkspace) {
    if (!listed.some((l) => l.id === o.id)) {
      listed.push({ id: o.id, name: o.name, withoutWorkspace: true });
    }
  }
  return listed.sort((a, b) => a.name.localeCompare(b.name));
}

/** The Account page's "Your organizations" card, drawn as its other cards
 * are. A failure to read the list says so in place of it. */
export default function YourOrganizations() {
  const [organizations, setOrganizations] = useState<Listed[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [leaving, setLeaving] = useState<Listed | null>(null);
  const [left, setLeft] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setOrganizations(await readOrganizations());
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <Box
      component="section"
      aria-label="Your organizations"
      sx={{
        p: 2,
        border: `1px solid ${tokenVar("border")}`,
        borderRadius: "16px",
        backgroundColor: tokenVar("widget"),
      }}
    >
      <Typography variant="body2" sx={{ fontWeight: 500 }}>
        Your organizations
      </Typography>
      <Typography variant="body2" sx={{
        color: "text.secondary"
      }}>
        Leaving one takes you out of its workspaces too. Its admins can invite you back.
      </Typography>
      <Stack spacing={1} sx={{ mt: 1.5 }}>
        {left !== null && (
          <Alert severity="success" onClose={() => setLeft(null)}>
            You left {left}.
          </Alert>
        )}
        {error !== null ? (
          <Alert severity="error" sx={{ overflowWrap: "anywhere" }}>
            Couldn't read which organizations you're in: {error}
          </Alert>
        ) : organizations === null ? (
          <CircularProgress size={20} />
        ) : organizations.length === 0 ? (
          <Typography variant="body2" sx={{
            color: "text.secondary"
          }}>
            You're not in any organization.
          </Typography>
        ) : (
          <Stack component="ul" aria-label="Organizations" sx={{ m: 0, p: 0, listStyle: "none" }}>
            {organizations.map((organization, index) => (
              <Box
                component="li"
                key={organization.id}
                aria-label={organization.name}
                sx={{
                  display: "flex",
                  flexWrap: "wrap",
                  alignItems: "center",
                  gap: 1,
                  py: 1,
                  borderTop: index === 0 ? "none" : `1px solid ${tokenVar("border")}`,
                }}
              >
                <Box sx={{ flex: "1 1 200px", minWidth: 0 }}>
                  <Typography variant="body2" sx={{ overflowWrap: "anywhere" }}>
                    {organization.name}
                  </Typography>
                  {organization.withoutWorkspace && (
                    <Typography variant="caption" sx={{
                      color: "text.secondary"
                    }}>
                      You're in none of its workspaces.
                    </Typography>
                  )}
                </Box>
                <Button
                  variant="outlined"
                  size="small"
                  startIcon={<LogOut size="1em" />}
                  onClick={() => setLeaving(organization)}
                  sx={{ whiteSpace: "nowrap" }}
                >
                  Leave
                </Button>
              </Box>
            ))}
          </Stack>
        )}
      </Stack>
      {leaving !== null && (
        <LeaveOrganizationDialog
          organization={leaving}
          onLeft={(name) => {
            setLeaving(null);
            setLeft(name);
            void load();
          }}
          onClose={() => setLeaving(null)}
        />
      )}
    </Box>
  );
}
