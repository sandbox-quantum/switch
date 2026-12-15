import { ChevronDown, ChevronRight, Eye, EyeOff, PencilLine } from 'lucide-react';
import { type ReactNode, useEffect, useId, useRef, useState } from 'react';
import {
  type CatalogCategory,
  type ConnectorIcon,
  type CustomConnectorFacts,
  audienceLabel,
  customSignInLabel,
} from '../contracts/connectors';
import {
  CATEGORIES,
  type CustomAudience,
  type CustomConnectorAuth,
  type CustomConnectorChecks,
  type CustomConnectorEdit,
  type CustomInspection,
  type CustomLinks,
  type CustomSignIn,
  type CustomTestResult,
  type CustomTool,
  ICON_TYPES,
  LINK_LABEL,
  type LinkFields as Links,
  NO_LINKS,
  type NewCustomConnector,
  SIGN_IN_LABEL,
  changesDataNote,
  linkFields,
  linkValid,
  linksPayload,
  linksValid,
  nameFromHost,
  readIconFile,
  serverHost,
} from '../model/custom-connectors';
import { Alert, AlertDescription } from '../primitives/alert';
import { Badge } from '../primitives/badge';
import { Button } from '../primitives/button';
import { DialogContentArea, DialogFooter, DialogHeader, DialogTitle } from '../primitives/dialog';
import { Field, FieldLabel } from '../primitives/field';
import { Input } from '../primitives/input';
import { RadioChoice, RadioGroup } from '../primitives/radio-group';
import { SegmentedControl } from '../primitives/segmented-control';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../primitives/select';
import { Spinner } from '../primitives/spinner';

/*
 * The custom connector forms, shared by the web dashboard and Switch Console.
 * Each renders a dialog's header, body and footer; the app draws the dialog
 * around it and passes its own way of calling Switch. What an app's call
 * throws is shown by its message, so an app words its failures before they
 * reach here.
 */

const SIGN_IN_HELP: Record<CustomSignIn, string> = {
  oauth: 'You sign in after adding it. Switch keeps the token encrypted.',
  api_key: 'Switch sends the key with every request, keeps it encrypted, and never shows it back.',
  none: 'Switch connects without credentials. Use this only for a public connector.',
};

/** What checking the server found out about how it signs in. */
function checkedLine(host: string, found: CustomInspection['auth_type']): string {
  if (found === 'oauth') return `${host} asks you to sign in. `;
  if (found === 'none') return `${host} needs no sign-in. `;
  return `Switch couldn't tell how ${host} signs in; it likely takes an API key. `;
}

function errorText(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

/** A labelled field whose label names its input. */
function LabelledField({
  label,
  children,
  className,
}: {
  label: string;
  children: (id: string) => ReactNode;
  className?: string;
}) {
  const id = useId();
  return (
    <Field className={className}>
      <FieldLabel htmlFor={id}>{label}</FieldLabel>
      {children(id)}
    </Field>
  );
}

function SectionTitle({ children }: { children: ReactNode }) {
  return <h3 className="text-sm font-medium text-foreground">{children}</h3>;
}

/** A tool list as chips, the ones that change data marked. */
export function ToolChips({ tools }: { tools: CustomTool[] }) {
  return (
    <div className="flex flex-wrap gap-1.5" aria-label="Tools">
      {tools.map((tool) => (
        <Badge
          key={tool.name}
          variant="outline"
          className={
            tool.changes_data
              ? 'h-6 border-border-warning px-2 font-mono text-[11px] text-foreground-warning'
              : 'h-6 px-2 font-mono text-[11px]'
          }
          title={tool.changes_data ? 'Changes data' : tool.description || undefined}
        >
          {tool.changes_data && <PencilLine />}
          {tool.name}
        </Badge>
      ))}
    </div>
  );
}

/**
 * A custom connector's tools, on its page: listed live from its server with
 * the person's own connection, so only once they are connected. `listTools`
 * must keep its identity between renders.
 */
export function CustomConnectorTools({
  slug,
  name,
  connected,
  listTools,
}: {
  slug: string;
  name: string;
  connected: boolean;
  listTools: (slug: string) => Promise<CustomTool[]>;
}) {
  const [tools, setTools] = useState<CustomTool[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    setTools(null);
    setError(null);
    if (!connected) return;
    let current = true;
    listTools(slug).then(
      (listed) => current && setTools(listed),
      (err: unknown) => current && setError(errorText(err))
    );
    return () => {
      current = false;
    };
  }, [slug, connected, listTools]);
  const writes = tools ? changesDataNote(tools) : null;

  return (
    <section aria-label="Tools" className="flex flex-col gap-3">
      <h2 className="flex items-baseline gap-2 text-sm font-semibold text-foreground">
        Tools
        {tools && <span className="font-normal text-foreground-muted">{tools.length}</span>}
      </h2>
      {!connected ? (
        <p className="text-sm text-foreground-muted">Connect {name} to see its tools.</p>
      ) : error ? (
        <p className="text-sm text-destructive">Couldn&apos;t list its tools: {error}</p>
      ) : tools === null ? (
        <Spinner />
      ) : (
        <>
          {writes && <p className="text-sm text-foreground-muted">{writes} They are marked.</p>}
          <ToolChips tools={tools} />
        </>
      )}
    </section>
  );
}

/** The connector's own pages, each optional and https only. */
function LinkInputs({ links, onChange }: { links: Links; onChange: (links: Links) => void }) {
  return (
    <div className="flex flex-col gap-3">
      {(Object.keys(LINK_LABEL) as (keyof Links)[]).map((field) => {
        const bad = !linkValid(links[field]);
        return (
          <LabelledField key={field} label={LINK_LABEL[field]}>
            {(id) => (
              <>
                <Input
                  id={id}
                  autoComplete="off"
                  placeholder="https://"
                  value={links[field]}
                  aria-invalid={bad || undefined}
                  onChange={(event) => onChange({ ...links, [field]: event.target.value })}
                />
                {bad && <p className="text-xs text-destructive">Use an https:// address.</p>}
              </>
            )}
          </LabelledField>
        );
      })}
    </div>
  );
}

const SHARE_NOTE = 'Only workspace admins can share a connector with everyone.';

/** Who can use the connector. Only a workspace admin may share it with everyone. */
function AudienceChoice({
  admin,
  workspaceName,
  value,
  onChange,
}: {
  admin: boolean;
  workspaceName: string;
  value: CustomAudience;
  onChange: (audience: CustomAudience) => void;
}) {
  return (
    <section aria-label="Who can use it" className="flex flex-col gap-2">
      <SectionTitle>Who can use it</SectionTitle>
      <RadioGroup
        aria-label="Who can use it"
        value={value}
        onValueChange={(next) => onChange(next as CustomAudience)}
      >
        <RadioChoice value="personal" label="Only me" hint="For the agents you choose." />
        {admin && (
          <RadioChoice
            value="workspace"
            label={`Everyone in ${workspaceName}`}
            hint="Anyone here can connect it."
          />
        )}
      </RadioGroup>
      {!admin && <p className="text-xs text-foreground-muted">{SHARE_NOTE}</p>}
    </section>
  );
}

/** The category, one of those Switch takes, or none. */
function CategoryField({
  value,
  onChange,
  categories,
}: {
  value: string | null;
  onChange: (category: string | null) => void;
  categories?: readonly CatalogCategory[];
}) {
  const baseLabels =
    categories && categories.length > 0 ? categories.map((c) => c.label) : [...CATEGORIES];
  // Keep a legacy saved value (e.g., "CRM") selectable when editing an older custom connector.
  const options = value && !baseLabels.includes(value) ? [value, ...baseLabels] : baseLabels;
  return (
    <Field>
      <FieldLabel>Category</FieldLabel>
      <Select value={value} onValueChange={(next) => onChange(next ?? null)}>
        <SelectTrigger aria-label="Category" className="w-full">
          <SelectValue>{value ?? 'None'}</SelectValue>
        </SelectTrigger>
        <SelectContent>
          <SelectItem value={null}>None</SelectItem>
          {options.map((category) => (
            <SelectItem key={category} value={category}>
              {category}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </Field>
  );
}

/**
 * Changing the icon: an image the person uploads (read here, never sent
 * anywhere but Switch), the server's own as Switch fetches it, or none, which
 * draws the app's own mark. `siteIcon` resolves null where the server has none.
 */
function IconControls({
  hasIcon,
  siteIcon,
  onIcon,
}: {
  hasIcon: boolean;
  /** Null while there is no address to fetch it from. */
  siteIcon: (() => Promise<string | null>) | null;
  onIcon: (iconDataUrl: string | null) => void;
}) {
  const input = useRef<HTMLInputElement>(null);
  const [error, setError] = useState<string | null>(null);
  const [fetching, setFetching] = useState(false);

  const upload = async (file: File | undefined) => {
    if (!file) return;
    setError(null);
    try {
      onIcon(await readIconFile(file));
    } catch (err) {
      setError(errorText(err));
    }
  };

  const fetchSiteIcon = async () => {
    if (!siteIcon) return;
    setError(null);
    setFetching(true);
    try {
      const found = await siteIcon();
      if (found) onIcon(found);
      else setError('Switch found no icon for that connector. Upload one instead.');
    } catch (err) {
      setError(errorText(err));
    } finally {
      setFetching(false);
    }
  };

  return (
    <div className="flex flex-col gap-1">
      <div className="flex flex-wrap gap-1.5">
        <Button size="sm" variant="outline" onClick={() => input.current?.click()}>
          Upload icon
        </Button>
        <Button
          size="sm"
          variant="ghost"
          disabled={!siteIcon || fetching}
          onClick={() => void fetchSiteIcon()}
        >
          {fetching && <Spinner />}
          Use site icon
        </Button>
        {hasIcon && (
          <Button
            size="sm"
            variant="ghost"
            onClick={() => {
              setError(null);
              onIcon(null);
            }}
          >
            No icon
          </Button>
        )}
      </div>
      <input
        ref={input}
        type="file"
        hidden
        accept={ICON_TYPES.join(',')}
        onChange={(event) => {
          void upload(event.target.files?.[0]);
          event.target.value = '';
        }}
      />
      {error ? (
        <p className="text-xs text-destructive" role="alert">
          {error}
        </p>
      ) : (
        <p className="text-xs text-foreground-muted">PNG, JPEG, WebP, ICO or GIF, up to 64 KB.</p>
      )}
    </div>
  );
}

/** The icon beside the name, and the ways to change it. */
function NameAndIcon({
  Icon,
  slug,
  name,
  onName,
  icon,
  siteIcon,
  onIcon,
}: {
  Icon: ConnectorIcon;
  slug: string;
  name: string;
  onName: (name: string) => void;
  icon: string | null;
  siteIcon: (() => Promise<string | null>) | null;
  onIcon: (icon: string | null) => void;
}) {
  return (
    <div className="flex items-start gap-3">
      <div className="pt-6" data-testid="custom-connector-icon">
        <Icon slug={slug} name={name} size="lg" iconUrl={icon} />
      </div>
      <div className="flex flex-1 flex-col gap-2">
        <LabelledField label="Name">
          {(id) => <Input id={id} value={name} onChange={(event) => onName(event.target.value)} />}
        </LabelledField>
        <IconControls hasIcon={icon !== null} siteIcon={siteIcon} onIcon={onIcon} />
      </div>
    </div>
  );
}

function DescriptionField({
  value,
  onChange,
}: {
  value: string;
  onChange: (description: string) => void;
}) {
  return (
    <LabelledField label="Description">
      {(id) => (
        <Input
          id={id}
          placeholder="What your agents use it for"
          value={value}
          onChange={(event) => onChange(event.target.value)}
        />
      )}
    </LabelledField>
  );
}

/** The description, category and links, none of them needed, folded away until opened. */
function MoreInfo({
  description,
  onDescription,
  category,
  onCategory,
  categories,
  links,
  onLinks,
}: {
  description: string;
  onDescription: (description: string) => void;
  category: string | null;
  onCategory: (category: string | null) => void;
  categories?: readonly CatalogCategory[];
  links: Links;
  onLinks: (links: Links) => void;
}) {
  const [open, setOpen] = useState(false);
  return (
    <div>
      <Button
        size="sm"
        variant="ghost"
        className="-ml-2"
        onClick={() => setOpen(!open)}
        aria-expanded={open}
      >
        {open ? <ChevronDown /> : <ChevronRight />}
        More info (optional)
      </Button>
      {open && (
        <div className="flex flex-col gap-3 pt-3">
          <DescriptionField value={description} onChange={onDescription} />
          <CategoryField value={category} onChange={onCategory} categories={categories} />
          <LinkInputs links={links} onChange={onLinks} />
        </div>
      )}
    </div>
  );
}

/** Reports `busy` to the app, which keeps its dialog open meanwhile. */
function useReportBusy(busy: boolean, onBusyChange: (busy: boolean) => void) {
  useEffect(() => {
    onBusyChange(busy);
  }, [busy, onBusyChange]);
}

/**
 * Adding a custom connector: a remote MCP server the catalogue does not
 * list, by its address. Only the address shows until checking it succeeds;
 * the rest of the form, filled from what the check found, shows until the
 * address changes. The name follows the address until it is edited, and
 * the icon is the server's own, as Switch fetches it, until one is chosen.
 * Checking the server picks how it signs in; testing it lists its tools, or
 * for a sign-in finds where it starts, and only a server that passed for the
 * inputs as they are now can be added. `onAdd` saves it and does whatever
 * comes next (a sign-in, for one that takes one); what it throws is shown here.
 * `checks` and `onBusyChange` must keep their identity between renders.
 */
export function AddCustomConnectorForm({
  Icon,
  checks,
  admin,
  workspaceName,
  categories,
  onAdd,
  onClose,
  onBusyChange,
}: {
  Icon: ConnectorIcon;
  checks: CustomConnectorChecks;
  /** Whether the person may share it with everyone in the workspace. */
  admin: boolean;
  workspaceName: string;
  /** Ordered browse taxonomy from the server; falls back to defaults when absent. */
  categories?: readonly CatalogCategory[];
  onAdd: (connector: NewCustomConnector) => Promise<void>;
  onClose: () => void;
  onBusyChange: (busy: boolean) => void;
}) {
  const [url, setUrl] = useState('');
  const [urlTouched, setUrlTouched] = useState(false);
  const [name, setName] = useState('');
  const [nameEdited, setNameEdited] = useState(false);
  const [description, setDescription] = useState('');
  const [descriptionEdited, setDescriptionEdited] = useState(false);
  const [category, setCategory] = useState<string | null>(null);
  const [icon, setIcon] = useState<string | null>(null);
  const [iconChosen, setIconChosen] = useState(false);
  const [signIn, setSignIn] = useState<CustomSignIn>('oauth');
  const [checking, setChecking] = useState(false);
  const [checked, setChecked] = useState<CustomInspection | null>(null);
  const [headerName, setHeaderName] = useState('Authorization');
  const [prefix, setPrefix] = useState('Bearer');
  const [key, setKey] = useState('');
  const [showKey, setShowKey] = useState(false);
  const [audience, setAudience] = useState<CustomAudience>('personal');
  const [testing, setTesting] = useState(false);
  // A test's result, with the inputs it was for: it counts only while they are still these.
  const [testResult, setTested] = useState<
    (CustomTestResult & { for: string; error?: string }) | null
  >(null);
  const [adding, setAdding] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [links, setLinks] = useState(NO_LINKS);

  const address = url.trim();
  const latestAddress = useRef(address);
  latestAddress.current = address;
  const host = serverHost(url);
  const busy = checking || testing || adding;
  useReportBusy(busy, onBusyChange);

  // The server's own icon, fetched by Switch once typing pauses, until the person picks one.
  useEffect(() => {
    if (host === null || iconChosen) return;
    let current = true;
    const timer = setTimeout(() => {
      checks.icon(address).then(
        // A miss leaves what checking the server found, if anything: a new address cleared it.
        (found) => current && found && setIcon(found),
        (err: unknown) => console.warn("Could not fetch the server's icon", err)
      );
    }, 400);
    return () => {
      current = false;
      clearTimeout(timer);
    };
  }, [address, host, iconChosen, checks]);

  const auth: CustomConnectorAuth = {
    url: address,
    auth_type: signIn,
    header_name: signIn === 'api_key' ? headerName.trim() : null,
    header_prefix: signIn === 'api_key' && prefix.trim() !== '' ? `${prefix.trim()} ` : null,
    api_key: signIn === 'api_key' ? key.trim() : null,
  };
  const tried = JSON.stringify(auth);
  const tested = testResult?.for === tried ? testResult : null;
  const urlError = urlTouched && address !== '' && host === null;
  const complete =
    host !== null &&
    name.trim() !== '' &&
    (signIn !== 'api_key' || (key.trim() !== '' && headerName.trim() !== '')) &&
    linksValid(links);
  const passed =
    tested !== null && (signIn === 'oauth' ? tested.sign_in_ready === true : tested.tools !== null);

  // Anything the test depended on changing makes it stale.
  const untested = () => {
    setTested(null);
    setError(null);
  };

  const changeUrl = (next: string) => {
    setUrl(next);
    setChecked(null);
    untested();
    if (!iconChosen) setIcon(null);
    if (!descriptionEdited) setDescription('');
    const nextHost = serverHost(next);
    if (!nameEdited) setName(nextHost ? nameFromHost(nextHost) : '');
  };

  const check = async () => {
    setChecking(true);
    setError(null);
    const asked = address;
    try {
      const found = await checks.inspect(asked);
      if (latestAddress.current !== asked) return;
      setChecked(found);
      setSignIn(found.auth_type ?? 'api_key');
      setTested(null);
      if (!nameEdited && found.suggested_name) setName(found.suggested_name);
      if (!descriptionEdited && found.suggested_description)
        setDescription(found.suggested_description);
      if (!iconChosen && found.icon_data_url) setIcon(found.icon_data_url);
    } catch (err) {
      if (latestAddress.current !== asked) return;
      setChecked(null);
      setError(errorText(err));
    } finally {
      setChecking(false);
    }
  };

  const test = async () => {
    setTesting(true);
    setError(null);
    try {
      setTested({ for: tried, ...(await checks.test(auth)) });
    } catch (err) {
      setTested({ for: tried, tools: null, sign_in_ready: null, error: errorText(err) });
    } finally {
      setTesting(false);
    }
  };

  const add = async () => {
    setAdding(true);
    setError(null);
    try {
      await onAdd({
        ...auth,
        name: name.trim(),
        description: description.trim(),
        category,
        links: linksPayload(links),
        icon_data_url: icon,
        audience,
      });
    } catch (err) {
      setError(errorText(err));
      setAdding(false);
    }
  };

  const writes = tested?.tools ? changesDataNote(tested.tools) : null;
  const keyed = (set: (value: string) => void) => (event: { target: { value: string } }) => {
    set(event.target.value);
    untested();
  };

  return (
    <>
      <DialogHeader showCloseButton={!busy}>
        <DialogTitle>Add a custom connector</DialogTitle>
      </DialogHeader>
      <DialogContentArea className="pt-0">
        <div className="flex flex-col gap-5">
          <p className="text-sm text-foreground-muted">
            Add a connector that the catalogue doesn&apos;t list. Only the agents you choose can use
            it.
          </p>
          <div className="flex items-end gap-2">
            <LabelledField label="Connector URL" className="flex-1">
              {(id) => (
                <Input
                  id={id}
                  autoFocus
                  autoComplete="off"
                  placeholder="https://mcp.example.com/mcp"
                  value={url}
                  aria-invalid={urlError || undefined}
                  onChange={(event) => changeUrl(event.target.value)}
                  onBlur={() => setUrlTouched(true)}
                />
              )}
            </LabelledField>
            <Button
              variant={checked ? 'outline' : 'default'}
              disabled={host === null || busy}
              onClick={() => void check()}
            >
              {checking && <Spinner />}
              Check connector
            </Button>
          </div>
          {urlError && <p className="-mt-3 text-xs text-destructive">Use an https:// address.</p>}
          {!checked && error && (
            <Alert variant="destructive">
              <AlertDescription>{error}</AlertDescription>
            </Alert>
          )}
          {checked && (
            <>
              <NameAndIcon
                Icon={Icon}
                slug="custom-preview"
                name={name}
                onName={(next) => {
                  setName(next);
                  setNameEdited(true);
                }}
                icon={icon}
                siteIcon={host === null ? null : () => checks.icon(address)}
                onIcon={(next) => {
                  setIcon(next);
                  setIconChosen(true);
                }}
              />
              <section aria-label="Sign-in" className="flex flex-col gap-2">
                <SectionTitle>Sign-in</SectionTitle>
                <SegmentedControl
                  className="w-fit"
                  ariaLabel="How to sign in"
                  value={signIn}
                  onChange={(next) => {
                    setSignIn(next);
                    untested();
                  }}
                  options={(['oauth', 'api_key', 'none'] as const).map((way) => ({
                    value: way,
                    label: SIGN_IN_LABEL[way],
                  }))}
                />
                <p className="text-xs text-foreground-muted">
                  {checked && host && checkedLine(host, checked.auth_type)}
                  {SIGN_IN_HELP[signIn]}
                </p>
                {signIn === 'api_key' && (
                  <div className="flex flex-col gap-2 pt-1">
                    <div className="flex gap-3">
                      <LabelledField label="Header" className="w-40 shrink-0">
                        {(id) => (
                          <Input id={id} value={headerName} onChange={keyed(setHeaderName)} />
                        )}
                      </LabelledField>
                      <LabelledField label="Prefix" className="w-24 shrink-0">
                        {(id) => <Input id={id} value={prefix} onChange={keyed(setPrefix)} />}
                      </LabelledField>
                      <LabelledField label="API key" className="flex-1">
                        {(id) => (
                          <div className="relative">
                            <Input
                              id={id}
                              className="pr-8"
                              type={showKey ? 'text' : 'password'}
                              autoComplete="off"
                              value={key}
                              onChange={keyed(setKey)}
                            />
                            <Button
                              size="icon-xs"
                              variant="ghost"
                              className="absolute top-1 right-1"
                              aria-label={showKey ? 'Hide key' : 'Show key'}
                              onClick={() => setShowKey(!showKey)}
                            >
                              {showKey ? <EyeOff /> : <Eye />}
                            </Button>
                          </div>
                        )}
                      </LabelledField>
                    </div>
                    <p className="text-xs text-foreground-muted">
                      Never expires; only {name.trim() || 'the connector'} can revoke it. Switch
                      keeps it until you remove the connector.
                    </p>
                  </div>
                )}
              </section>

              <AudienceChoice
                admin={admin}
                workspaceName={workspaceName}
                value={audience}
                onChange={setAudience}
              />

              <section aria-label="Test connector" className="flex flex-col gap-2.5">
                {tested?.tools && (
                  <>
                    <Alert variant="success">
                      <AlertDescription>
                        Connector works. {tested.tools.length} tools.
                        {writes && ` ${writes}`}
                      </AlertDescription>
                    </Alert>
                    <ToolChips tools={tested.tools} />
                  </>
                )}
                {signIn === 'oauth' && tested?.sign_in_ready === true && (
                  <Alert variant="success">
                    <AlertDescription>
                      Sign-in is ready. You sign in to {host} once it is added.
                    </AlertDescription>
                  </Alert>
                )}
                {signIn === 'oauth' && tested?.sign_in_ready === false && (
                  <Alert variant="destructive">
                    <AlertDescription>
                      {host} doesn&apos;t offer a sign-in Switch can use.
                    </AlertDescription>
                  </Alert>
                )}
                {tested?.error && (
                  <Alert variant="destructive">
                    <AlertDescription>{tested.error}</AlertDescription>
                  </Alert>
                )}
                {error && (
                  <Alert variant="destructive">
                    <AlertDescription>{error}</AlertDescription>
                  </Alert>
                )}
              </section>

              <MoreInfo
                description={description}
                onDescription={(next) => {
                  setDescription(next);
                  setDescriptionEdited(true);
                }}
                category={category}
                onCategory={setCategory}
                categories={categories}
                links={links}
                onLinks={setLinks}
              />
            </>
          )}
        </div>
      </DialogContentArea>
      <DialogFooter>
        <Button variant="outline" onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        {!checked ? null : passed ? (
          <Button disabled={!complete || busy} onClick={() => void add()}>
            {adding && <Spinner />}
            Add connector
          </Button>
        ) : (
          <Button disabled={!complete || busy} onClick={() => void test()}>
            {testing && <Spinner />}
            Test connector
          </Button>
        )}
      </DialogFooter>
    </>
  );
}

/** What the edit form starts from: the connector as `GET /service-connections` lists it. */
export type EditableCustomConnector = {
  slug: string;
  name: string;
  description: string;
  category: string | null;
  links: CustomLinks | null;
  auth_type: CustomSignIn;
  custom: CustomConnectorFacts;
};

/**
 * Editing a custom connector, for whoever added it and workspace admins:
 * how it reads (name, description, category, icon, links), and for an
 * admin who can use it. Its address and sign-in are fixed: changing either
 * is a different connector, so it is removed and added again. `onSave` saves
 * the edit; what it throws is shown here. `onBusyChange` must keep its
 * identity between renders.
 */
export function EditCustomConnectorForm({
  Icon,
  connector,
  workspaceName,
  categories,
  siteIcon,
  onSave,
  onClose,
  onBusyChange,
}: {
  Icon: ConnectorIcon;
  connector: EditableCustomConnector;
  workspaceName: string;
  /** Ordered browse taxonomy from the server; falls back to defaults when absent. */
  categories?: readonly CatalogCategory[];
  /** The server's own icon as Switch fetches it; null where it has none. */
  siteIcon: (url: string) => Promise<string | null>;
  onSave: (edit: CustomConnectorEdit) => Promise<void>;
  onClose: () => void;
  onBusyChange: (busy: boolean) => void;
}) {
  const { custom } = connector;
  const [name, setName] = useState(connector.name);
  const [description, setDescription] = useState(connector.description);
  const [category, setCategory] = useState(connector.category);
  const [icon, setIcon] = useState(custom.icon_data_url);
  const [links, setLinks] = useState(() => linkFields(connector.links));
  const [audience, setAudience] = useState(custom.audience);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useReportBusy(saving, onBusyChange);
  const complete = name.trim() !== '' && linksValid(links);

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      await onSave({
        name: name.trim(),
        description: description.trim(),
        category,
        links: linksPayload(links),
        icon_data_url: icon,
        ...(custom.can_change_audience && { audience }),
      });
    } catch (err) {
      setError(errorText(err));
      setSaving(false);
    }
  };

  return (
    <>
      <DialogHeader showCloseButton={!saving}>
        <DialogTitle>Edit {connector.name}</DialogTitle>
      </DialogHeader>
      <DialogContentArea className="pt-0">
        <div className="flex flex-col gap-5">
          <NameAndIcon
            Icon={Icon}
            slug={connector.slug}
            name={name}
            onName={setName}
            icon={icon}
            siteIcon={() => siteIcon(custom.url)}
            onIcon={setIcon}
          />

          <section aria-label="Connector URL and sign-in" className="flex flex-col gap-2">
            <div className="flex gap-3">
              <LabelledField label="Connector URL" className="flex-1">
                {(id) => <Input id={id} disabled value={custom.url} />}
              </LabelledField>
              <LabelledField label="Sign-in" className="flex-1">
                {(id) => (
                  <Input id={id} disabled value={customSignInLabel(connector.auth_type, custom)} />
                )}
              </LabelledField>
            </div>
            <p className="text-xs text-foreground-muted">
              To change the URL or sign-in, remove the connector and add it again.
            </p>
          </section>

          {custom.can_change_audience ? (
            <AudienceChoice
              admin
              workspaceName={workspaceName}
              value={audience}
              onChange={setAudience}
            />
          ) : (
            <section aria-label="Who can use it" className="flex flex-col gap-1">
              <SectionTitle>Who can use it</SectionTitle>
              <p className="text-sm">{audienceLabel(custom, workspaceName)}</p>
              <p className="text-xs text-foreground-muted">{SHARE_NOTE}</p>
            </section>
          )}
          <MoreInfo
            description={description}
            onDescription={setDescription}
            category={category}
            onCategory={setCategory}
            categories={categories}
            links={links}
            onLinks={setLinks}
          />
          {error && (
            <Alert variant="destructive">
              <AlertDescription>{error}</AlertDescription>
            </Alert>
          )}
        </div>
      </DialogContentArea>
      <DialogFooter>
        <Button variant="outline" onClick={onClose} disabled={saving}>
          Cancel
        </Button>
        <Button disabled={!complete || saving} onClick={() => void save()}>
          {saving && <Spinner />}
          Save
        </Button>
      </DialogFooter>
    </>
  );
}
