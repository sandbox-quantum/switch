/**
 * What the first-run steps read from and send to a Switch server, as its
 * gateway API shapes them. Shared by Console and the web dashboard.
 */

/** The license Switch is offered under; `version` changes with its text. */
export type LicenseText = {
  version: string;
  text: string;
};

/** The license's current version and the one the signed-in person accepted, if any. */
export type LicenseAcceptance = {
  version: string;
  accepted_version: string | null;
  accepted_at: string | null;
};

export type TeamSurveyAnswers = {
  company_size: string;
  role: string;
  use_cases: string[];
  /** "How did you hear about Switch?", which a person may leave. */
  heard_from: string | null;
};

/** "Tell us about your team": the choices, which the server keeps, and the
 * signed-in person's answers once given. */
export type TeamSurvey = {
  choices: { [K in keyof TeamSurveyAnswers]-?: string[] };
  answers: TeamSurveyAnswers | null;
  answered_at: string | null;
  /** Whether the person is asked: they created an organization. Someone who
   * joined one is not. Absent from a server from before it said. */
  asked?: boolean;
};
