import { AnimatePresence, motion, useReducedMotion } from 'motion/react';
import { type FormEvent, useState } from 'react';
import type { TeamSurvey, TeamSurveyAnswers } from '../contracts/onboarding';
import type { OnboardingTelemetry } from '../model/first-run';
import { Alert } from '../primitives/alert';
import { Button } from '../primitives/button';
import { Spinner } from '../primitives/spinner';
import { FIRST_RUN_PRIMARY_BUTTON, SignUpSteps, useStepShown } from './first-run';

const PILL =
  'cursor-pointer rounded-full border px-4 py-1.5 text-sm transition-colors aria-checked:border-neutral-900 aria-checked:bg-neutral-900 aria-checked:text-white emdark:aria-checked:border-white emdark:aria-checked:bg-white emdark:aria-checked:text-neutral-900';
const PILL_OFF =
  'border-black/15 bg-white/70 text-neutral-700 hover:border-black/30 emdark:border-white/15 emdark:bg-white/5 emdark:text-neutral-300 emdark:hover:border-white/30';

/** How far each half of the questions slides sideways as the other takes its place. */
const SLIDE_PX = 24;
const SLIDE = {
  enter: (direction: number) => ({ opacity: 0, x: direction * SLIDE_PX }),
  center: { opacity: 1, x: 0 },
  exit: (direction: number) => ({ opacity: 0, x: -direction * SLIDE_PX }),
};

function Choice({
  id,
  label,
  choices,
  value,
  onChange,
}: {
  id: string;
  label: string;
  choices: string[];
  value: string | null;
  onChange: (value: string) => void;
}) {
  return (
    <div className="flex flex-col gap-3">
      <span id={id} className="text-sm font-medium">
        {label}
      </span>
      <div role="radiogroup" aria-labelledby={id} className="flex flex-wrap gap-2">
        {choices.map((choice) => (
          <button
            key={choice}
            type="button"
            role="radio"
            aria-checked={value === choice}
            className={`${PILL} ${value === choice ? '' : PILL_OFF}`}
            onClick={() => onChange(choice)}
          >
            {choice}
          </button>
        ))}
      </div>
    </div>
  );
}

export type TeamSurveyStepProps = {
  /** The survey as the server has it: its choices, and no answers yet. */
  survey: TeamSurvey;
  /** Sends the answers; resolves to the survey as the server now has it. */
  answerSurvey: (answers: TeamSurveyAnswers) => Promise<TeamSurvey>;
  /** The server saved the answers. */
  onAnswered: (survey: TeamSurvey) => void;
  telemetry: OnboardingTelemetry;
};

/** "Tell us about your team": asked once, of the person who set up the
 * organization, as sign-up's last step. The card's content; `BuddyFrame`
 * draws the page around it. */
export function TeamSurveyStep({
  survey,
  answerSurvey,
  onAnswered,
  telemetry,
}: TeamSurveyStepProps) {
  const [companySize, setCompanySize] = useState<string | null>(null);
  const [role, setRole] = useState<string | null>(null);
  const [useCases, setUseCases] = useState<string[]>([]);
  const [heardFrom, setHeardFrom] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Asked in two halves: who they are, then what they'll use Switch for.
  const [secondHalf, setSecondHalf] = useState(false);
  const reduced = useReducedMotion() ?? false;
  const direction = secondHalf ? 1 : -1;
  const aboutThem = companySize !== null && role !== null;
  const complete = aboutThem && useCases.length > 0;
  useStepShown('team_survey', telemetry);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (companySize === null || role === null || useCases.length === 0) return;
    setSubmitting(true);
    setError(null);
    const answers: TeamSurveyAnswers = {
      company_size: companySize,
      role,
      use_cases: useCases,
      heard_from: heardFrom,
    };
    try {
      const answered = await answerSurvey(answers);
      telemetry.done('survey_answered');
      onAnswered(answered);
    } catch (err) {
      telemetry.failed('survey_answered', err);
      setError(`Couldn't save your answers: ${err instanceof Error ? err.message : String(err)}`);
      setSubmitting(false);
    }
  };

  return (
    <>
      <SignUpSteps active={3} />
      <form onSubmit={(e) => void submit(e)} className="flex flex-col gap-6">
        {error && <Alert variant="destructive">{error}</Alert>}
        <AnimatePresence mode="wait" initial={false} custom={direction}>
          <motion.div
            key={secondHalf ? 'uses' : 'about'}
            className="flex flex-col gap-6"
            custom={direction}
            variants={reduced ? undefined : SLIDE}
            initial="enter"
            animate="center"
            exit="exit"
            transition={{
              type: 'spring',
              stiffness: 260,
              damping: 30,
              opacity: { duration: 0.18 },
            }}
          >
            {secondHalf ? (
              <>
                <fieldset className="flex flex-col gap-3">
                  <legend className="mb-3 text-sm font-medium">Primary use cases</legend>
                  {survey.choices.use_cases.map((useCase) => (
                    <label
                      key={useCase}
                      className="flex cursor-pointer items-center gap-3 rounded-xl border border-black/10 bg-white/70 px-4 py-2.5 text-sm has-checked:border-neutral-900 emdark:border-white/10 emdark:bg-white/5 emdark:has-checked:border-white"
                    >
                      <input
                        type="checkbox"
                        className="size-4 accent-neutral-900 emdark:accent-white"
                        checked={useCases.includes(useCase)}
                        onChange={(e) =>
                          setUseCases((chosen) =>
                            e.target.checked
                              ? [...chosen, useCase]
                              : chosen.filter((each) => each !== useCase)
                          )
                        }
                      />
                      {useCase}
                    </label>
                  ))}
                </fieldset>
                {survey.choices.heard_from && survey.choices.heard_from.length > 0 && (
                  <Choice
                    id="heard-from"
                    label="How did you hear about Switch? (optional)"
                    choices={survey.choices.heard_from}
                    value={heardFrom}
                    onChange={setHeardFrom}
                  />
                )}
                <div className="flex items-center gap-2">
                  <Button
                    type="button"
                    variant="outline"
                    className="h-10 px-4"
                    disabled={submitting}
                    onClick={() => setSecondHalf(false)}
                  >
                    Back
                  </Button>
                  <Button
                    type="submit"
                    className={`${FIRST_RUN_PRIMARY_BUTTON} flex-1`}
                    disabled={!complete || submitting}
                  >
                    {submitting && <Spinner className="size-4" />}
                    Continue
                  </Button>
                </div>
              </>
            ) : (
              <>
                <Choice
                  id="company-size"
                  label="Company size"
                  choices={survey.choices.company_size}
                  value={companySize}
                  onChange={setCompanySize}
                />
                <Choice
                  id="your-role"
                  label="Your role"
                  choices={survey.choices.role}
                  value={role}
                  onChange={setRole}
                />
                <Button
                  type="button"
                  className={FIRST_RUN_PRIMARY_BUTTON}
                  disabled={!aboutThem}
                  onClick={() => setSecondHalf(true)}
                >
                  Next
                </Button>
              </>
            )}
          </motion.div>
        </AnimatePresence>
      </form>
    </>
  );
}
