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
