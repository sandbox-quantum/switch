/**
 * The first-run steps a Switch server still asks of the signed-in person, as
 * its web dashboard asks them (`SetupGate` and `OnboardingPage` in `gateway/`).
 */

/**
 * The license the signed-in person has to accept before going on, as the
 * server ships it.
 */
export type OnboardingLicense = {
  /** What accepting names (`acceptLicense`); it changes with the text. */
  version: string;
  /** The license as the server ships it, hard-wrapped. */
  text: string;
  /**
   * `first`: the person has never accepted one, whether signing up or having
   * joined an organization. `changed`: they accepted an older version.
   */
  reason: 'first' | 'changed';
};

/**
 * What each "Tell us about your team" question may be answered with. The
 * server keeps the choices and refuses an answer that is not one of them.
 */
export type TeamSurveyChoices = {
  /** Answered with exactly one. */
  companySize: string[];
  /** Answered with exactly one. */
  role: string[];
  /** Answered with one or more, each once. */
  useCases: string[];
  /**
   * "How did you hear about Switch?", answered with at most one: a person may
   * leave it. Empty from a server older than the question, which asks none.
   */
  heardFrom: string[];
};

export type TeamSurveyAnswers = {
  companySize: string;
  role: string;
  useCases: string[];
  heardFrom: string | null;
};

/**
 * What a server still asks of the signed-in person before the app opens, each
 * null when it asks nothing. Where both are asked, the license comes first.
 *
 * - `license`: asked where the server onboards people (`gateway_onboarding`)
 *   or keeps organizations in the account every Switch product shares, of
 *   anyone who has not accepted the current version: someone signing up,
 *   someone who joined, and again whenever it changes. Where organizations
 *   are kept in that account, creating one is refused until it is accepted.
 * - `teamSurvey`: asked where the server onboards people, once, of someone
 *   who created an organization and has not answered it. Read in one of the
 *   person's workspaces, so it is null while they are in none.
 */
export type OnboardingState = {
  license: OnboardingLicense | null;
  teamSurvey: { choices: TeamSurveyChoices } | null;
};

/**
 * An organization the signed-in person is still a member of, though in none
 * of its workspaces, as being removed from their last one leaves them. They
 * may leave it (`leaveOrganization`); its admins can invite them back.
 */
export type OrganizationWithoutWorkspace = { id: string; name: string };

/**
 * The organizations the signed-in person may leave, being in none of their
 * workspaces. The server leaves out any whose members a directory keeps,
 * since leaving those happens there, and any the person is `org_admin` of.
 *
 * `unsupported` is a server older than the route, kept apart from an empty
 * list for the reason `PendingInvitations` gives.
 */
export type OrganizationsWithoutWorkspace =
  | { kind: 'listed'; organizations: OrganizationWithoutWorkspace[] }
  | { kind: 'unsupported' };

/**
 * An organization the signed-in person belongs to on a server, as Settings →
 * Account lists them, each with Leave: those of the workspaces they may enter
 * (`GET /organizations`) and those they are in none of the workspaces of
 * (`GET /organizations/without-workspace`), once each.
 */
export type MyOrganization = {
  id: string;
  name: string;
  /** False for one they are in none of the workspaces of. */
  inWorkspace: boolean;
};

/**
 * The person's organizations on a server. `unsupported` is a server older
 * than organizations, which has nothing to list or leave.
 */
export type MyOrganizations =
  | { kind: 'listed'; organizations: MyOrganization[] }
  | { kind: 'unsupported' };

/** Who receives what the person owns in a workspace they leave. */
export type LeaveHeir = { id: string; name: string; email: string };

/**
 * What leaving an organization would do, as the server answers it
 * (`GET /organizations/{id}/leave`) before anything changes: every client
 * shows this answer rather than working the facts out itself.
 */
export type LeaveOrganizationPreview = {
  organization: { id: string; name: string };
  /**
   * The organization's members are kept in the account every Switch product
   * shares, so leaving it also leaves it in Switch Trust.
   */
  linked: boolean;
  /** The workspaces the person leaves, each with who receives what they own there, or null for nobody. */
  workspaces: { id: string; name: string; handedOverTo: LeaveHeir | null }[];
  /** What leaving deletes (agents by name, devices and Cloud machines by count) or hands over. */
  belongings: {
    agents: string[];
    machines: number;
    cloudBoxes: number;
    serviceConnections: number;
    /**
     * Rooms the person started: they stay as they are, with the people in
     * them, for the organization's admins to manage; not handed over.
     */
    roomsKept: number;
    /** How many of each kind of thing (rooms, documents, templates…) go to the heir. */
    handedOver: Record<string, number>;
  };
  /** Why leaving is refused now, written for the person; null when it is not. */
  refusal: string | null;
};

/**
 * The preview, or `unsupported` from a server older than it, where leaving is
 * confirmed without one: such a server lets the person leave only an
 * organization they are in none of the workspaces of, so there is nothing to
 * hand over or delete.
 */
export type LeaveOrganizationPreviewResult =
  | { kind: 'preview'; preview: LeaveOrganizationPreview }
  | { kind: 'unsupported' };

/** The person has left; `warning` is the server's word on anything that did not go as asked. */
export type LeftOrganization = { warning: string | null };
