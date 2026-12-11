import { useQueryClient } from '@tanstack/react-query';
import { KeyRound, LogOut, Plus } from 'lucide-react';
import { type ReactNode, useState } from 'react';
import type { MachineLoginInput } from '../contracts/machine-logins';
import {
  type BoxLoginCandidate,
  type BoxModelLogin,
  boxLoginRemoval,
  boxLoginRemovalDescription,
  boxModelLoginSupport,
} from '../model/box-model-logins';
import { type ModelProvider, modelProviderLabel } from '../model/model-key-login';
import { Button } from '../primitives/button';
import { RelativeTime } from '../primitives/relative-time';
import { GiveMachineLogin, type OperationOutcome } from './give-machine-login';
import { RemoveProviderLoginDialog } from './remove-provider-login';

/** A box model login as the form gives it: the model-key login, for the model provider it names. */
export type BoxModelLoginInput = Extract<MachineLoginInput, { source: 'model-key' }>;

/**
 * The form giving a Switch Cloud box a model login: a model provider's key
 * (or, for Vertex AI, a service account key), with what that model
 * provider needs, sealed by the app (`give`) under the model provider's
 * box login id and taken up by the box. Giving one for a model provider the
 * box already has a login for replaces it.
 */
export function GiveBoxModelLogin({
  machineName,
  modelProviders,
  queryKey,
  give,
  outcome,
  failureText,
  sealing,
  onClose,
}: {
  machineName: string;
  /** The model providers the box takes a login for (`boxModelProviders`). */
  modelProviders: readonly ModelProvider[];
  queryKey: readonly unknown[];
  /** Seals and sends the login for its model provider; answers the operation the box takes it up with. */
  give: (login: BoxModelLoginInput) => Promise<string>;
  outcome: (operationId: string) => Promise<OperationOutcome>;
  failureText: (error: unknown, fallback: string) => string;
  sealing: { note: ReactNode; ready: boolean } | null;
  onClose: () => void;
}) {
  return (
    <GiveMachineLogin
      machineName={machineName}
      provider="model-login"
      providerName="Model login"
      account=""
      kinds={[{ value: 'model-key', label: 'Model provider key' }]}
      modelKey={boxModelLoginSupport(modelProviders)}
      thisComputer={false}
      browser={null}
      browserNote={null}
      queryKey={queryKey}
      give={(login) => {
        if (login.source !== 'model-key') throw new Error('A model login is a model provider key.');
        return give(login);
      }}
      outcome={outcome}
      failureText={failureText}
      sealing={sealing}
      onClose={onClose}
      title="Add a model login"
      hint={`Give ${machineName} a model provider’s key once. Every provider there that can use that model provider signs in with it, unless it has a login of its own. One for a model provider ${machineName} already has a login for replaces it.`}
      succeededText={`${machineName} has the login. Providers there without a login of their own use it.`}
    />
  );
}

/**
 * The Model logins section of a Switch Cloud box's AI providers: the box's
 * model logins, each with when it was last given, a form to add one, and
 * Remove, which asks first, naming the providers it signs out.
 */
export function BoxModelLoginsSection({
  machineName,
  logins,
  error,
  candidates,
  queryKey,
  addForm,
  remove,
  failureText,
}: {
  machineName: string;
  /** Undefined while they load. */
  logins: readonly BoxModelLogin[] | undefined;
  error: unknown;
  /** The providers on the box that could use a model login, to say what removing one signs out. */
  candidates: readonly BoxLoginCandidate[];
  /** The app's machine queries, read again once a login is removed. */
  queryKey: readonly unknown[];
  /** The add form (`GiveBoxModelLogin`), closed by `onClose`. */
  addForm: (onClose: () => void) => ReactNode;
  remove: (provider: ModelProvider) => Promise<void>;
  failureText: (error: unknown, fallback: string) => string;
}) {
  const queryClient = useQueryClient();
  const [adding, setAdding] = useState(false);
  const [removing, setRemoving] = useState<ModelProvider | null>(null);
  const list = logins ?? [];
  const closeForm = () => {
    setAdding(false);
    void queryClient.invalidateQueries({ queryKey });
  };
  return (
    <section aria-label="Model logins" className="mt-4 space-y-2">
      <div className="flex items-baseline justify-between gap-2">
        <div>
          <h3 className="text-[13px] font-medium text-foreground">Model logins</h3>
          <p className="text-[12px] text-[var(--fg-dim)]">
            A model provider login given once to {machineName}, for every provider there that can
            use it and has no login of its own.
          </p>
        </div>
        {!adding && (
          <Button size="sm" variant="ghost" onClick={() => setAdding(true)}>
            <Plus className="size-3.5" />
            Add a model login
          </Button>
        )}
      </div>
      {error !== null && error !== undefined && (
        <p role="alert" className="text-xs text-foreground-error">
          {failureText(error, `Could not list ${machineName}’s model logins.`)}
        </p>
      )}
      {logins !== undefined && list.length === 0 && !adding && (
        <p className="text-[13px] text-[var(--fg-dim)]">No model login yet.</p>
      )}
      {list.length > 0 && (
        <ul className="divide-y-[0.5px] divide-[var(--hair-soft)] text-[13px]">
          {list.map((login) => {
            const label = modelProviderLabel(login.modelProvider);
            return (
              <li key={login.modelProvider} className="flex items-center gap-2 py-1.5">
                <KeyRound className="size-3.5 text-[var(--fg-dim)]" />
                <span className="flex-1 truncate text-foreground">{label}</span>
                <span className="text-[12px] text-[var(--fg-dim)]">
                  Revision {login.revision}
                  {login.updatedAt && (
                    <>
                      {' · updated '}
                      <RelativeTime value={login.updatedAt} />
                    </>
                  )}
                </span>
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => setRemoving(login.modelProvider)}
                  aria-label={`Remove the ${label} model login from ${machineName}`}
                >
                  <LogOut className="size-3.5" />
                  Remove
                </Button>
              </li>
            );
          })}
        </ul>
      )}
      {adding && addForm(closeForm)}
      <RemoveProviderLoginDialog
        open={removing !== null}
        title={removing ? `Remove ${machineName}’s ${modelProviderLabel(removing)} login?` : ''}
        description={
          removing
            ? boxLoginRemovalDescription(
                removing,
                machineName,
                boxLoginRemoval(removing, candidates, list)
              )
            : ''
        }
        remove={async () => {
          await remove(removing!);
          await queryClient.invalidateQueries({ queryKey });
        }}
        onClose={() => setRemoving(null)}
      />
    </section>
  );
}
