import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { TeamSurvey, TeamSurveyAnswers } from '../contracts/onboarding';
import { TeamSurveyStep } from './team-survey-step';

const CHOICES: TeamSurvey['choices'] = {
  company_size: ['1-10', '11-50', '51-200'],
  role: ['AI / ML Engineer', 'Platform / DevOps', 'Other'],
  use_cases: ['Coding agents for my team', 'Agents in Slack or Teams', 'Internal tools'],
  heard_from: ['Search engine', 'A colleague or friend', 'Other'],
};
const SURVEY: TeamSurvey = { choices: CHOICES, answers: null, answered_at: null, asked: true };

function telemetry() {
  return { pageShown: vi.fn(), done: vi.fn(), failed: vi.fn(), refused: vi.fn() };
}

function renderStep({
  survey = SURVEY,
  answerSurvey = vi.fn(async (answers: TeamSurveyAnswers) => ({
    ...SURVEY,
    answers,
    answered_at: 'now',
  })),
} = {}) {
  const onAnswered = vi.fn();
  const reports = telemetry();
  render(
    <TeamSurveyStep
      survey={survey}
      answerSurvey={answerSurvey}
      onAnswered={onAnswered}
      telemetry={reports}
    />
  );
  return { answerSurvey, onAnswered, reports };
}

const pick = (group: string, choice: string) =>
  fireEvent.click(
    within(screen.getByRole('radiogroup', { name: group })).getByRole('radio', { name: choice })
  );
const continueButton = () => screen.getByRole('button', { name: 'Continue' });
/** On to the second half of the questions, once the first is answered. */
async function next() {
  fireEvent.click(screen.getByRole('button', { name: 'Next' }));
  await screen.findByRole('button', { name: 'Continue' });
}

afterEach(cleanup);

describe('TeamSurveyStep', () => {
  it('waits for the size, the role and a use case, then sends the answers', async () => {
    const { answerSurvey, onAnswered, reports } = renderStep();
    expect(reports.pageShown).toHaveBeenCalledWith('team_survey');
    expect(screen.getByText('Team').closest('li')).toHaveAttribute('aria-current', 'step');

    pick('Company size', '1-10');
    pick('Company size', '51-200');
    expect(screen.getByRole('button', { name: 'Next' })).toBeDisabled();
    pick('Your role', 'AI / ML Engineer');
    await next();
    expect(continueButton()).toBeDisabled();
    fireEvent.click(screen.getByRole('checkbox', { name: 'Internal tools' }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'Coding agents for my team' }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'Coding agents for my team' }));
    expect(continueButton()).toBeEnabled();
    fireEvent.click(continueButton());

    const answers = {
      company_size: '51-200',
      role: 'AI / ML Engineer',
      use_cases: ['Internal tools'],
      heard_from: null,
    };
    await waitFor(() => expect(answerSurvey).toHaveBeenCalledWith(answers));
    await waitFor(() =>
      expect(onAnswered).toHaveBeenCalledWith(expect.objectContaining({ answers }))
    );
    expect(reports.done).toHaveBeenCalledWith('survey_answered');
  });

  it('sends how they heard about Switch when given', async () => {
    const { answerSurvey } = renderStep();
    pick('Company size', '11-50');
    pick('Your role', 'Other');
    await next();
    fireEvent.click(screen.getByRole('checkbox', { name: 'Agents in Slack or Teams' }));
    pick('How did you hear about Switch? (optional)', 'A colleague or friend');
    fireEvent.click(continueButton());
    await waitFor(() =>
      expect(answerSurvey).toHaveBeenCalledWith(
        expect.objectContaining({ heard_from: 'A colleague or friend' })
      )
    );
  });

  it('leaves out how they heard about Switch where the server offers no choices', async () => {
    renderStep({ survey: { ...SURVEY, choices: { ...CHOICES, heard_from: [] } } });
    pick('Company size', '11-50');
    pick('Your role', 'Other');
    await next();
    expect(screen.queryByRole('radiogroup', { name: /How did you hear/ })).toBeNull();
  });

  it('says so when the answers cannot be saved, and stays on the questions', async () => {
    const { onAnswered, reports } = renderStep({
      answerSurvey: vi.fn(async () =>
        Promise.reject(new Error('company_size: must be one of: 1-10'))
      ),
    });
    pick('Company size', '1-10');
    pick('Your role', 'Other');
    await next();
    fireEvent.click(screen.getByRole('checkbox', { name: 'Internal tools' }));
    fireEvent.click(continueButton());

    expect(
      await screen.findByText("Couldn't save your answers: company_size: must be one of: 1-10")
    ).toBeInTheDocument();
    expect(onAnswered).not.toHaveBeenCalled();
    expect(reports.failed).toHaveBeenCalledWith('survey_answered', expect.any(Error));
    expect(continueButton()).toBeEnabled();
  });

  it('asks who they are first, and keeps those answers going back from the use cases', async () => {
    renderStep();
    expect(screen.queryByRole('checkbox', { name: 'Internal tools' })).toBeNull();
    pick('Company size', '11-50');
    pick('Your role', 'Other');
    await next();
    expect(screen.queryByRole('radiogroup', { name: 'Company size' })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Back' }));
    const size = await screen.findByRole('radiogroup', { name: 'Company size' });
    expect(within(size).getByRole('radio', { name: '11-50' })).toHaveAttribute(
      'aria-checked',
      'true'
    );
    expect(screen.getByRole('button', { name: 'Next' })).toBeEnabled();
  });
});
