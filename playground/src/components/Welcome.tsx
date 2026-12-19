import { observer } from "mobx-react-lite";
import { useState } from "react";
import { usePlayground } from "../state/context";
import { defaultDesigner, startDesign } from "../state/new-design";
import { describe } from "../switch";
import { href } from "../route";
import { Logo } from "../ui/icons";
import { NewDesignDialog } from "./NewDesignDialog";

const EXAMPLES = [
  { name: "Bakery landing page", brief: "A landing page for a small sourdough bakery: this morning's bake first, one order button, opening hours." },
  { name: "Event sign-up", brief: "A one-page sign-up for a community running club: date, route map placeholder, and a short form." },
  { name: "Pricing table", brief: "A pricing section with three plans, a monthly/yearly switch and a highlighted middle plan." },
  { name: "Portfolio", brief: "A minimal portfolio for an illustrator: a grid of work, an about section and a contact link." },
];

/** The first thing a person sees: what the playground does, and a few ways to start. */
export const Welcome = observer(function Welcome() {
  const { workspace, session } = usePlayground();
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const count = workspace.chats.chats.size;
  const first = session.user.name.split(" ")[0];

  const start = async (example: (typeof EXAMPLES)[number]) => {
    setBusy(example.name);
    setError(null);
    try {
      await startDesign(workspace, {
        name: example.name,
        brief: example.brief,
        designer: await defaultDesigner(workspace),
        otherAgents: [],
        people: [],
        routeToDesigner: true,
      });
    } catch (failure) {
      setError(`The design was not started: ${describe(failure)}`);
      setBusy(null);
    }
  };

  return (
    <section className="surface">
      <div className="welcome">
        <div className="welcome-inner">
          <Logo size={34} style={{ color: "var(--cobalt)" }} />
          <div>
            <h1>{count === 0 ? `Welcome, ${first}.` : "Pick up a design, or start one."}</h1>
          </div>
          <p className="lede">
            Describe a page and the designer builds it while you watch. The design shows live beside the chat; invite people to
            comment and agents to help.
          </p>
          <div className="prompts">
            {EXAMPLES.map((example) => (
              <button key={example.name} className="prompt" disabled={busy !== null} onClick={() => void start(example)}>
                <b>{busy === example.name ? "Starting…" : example.name}</b>
                <span>{example.brief}</span>
              </button>
            ))}
          </div>
          <div>
            <button className="btn dark big" onClick={() => setCreating(true)}>
              Start from a blank design
            </button>
          </div>
          {error && <div className="inline-error">{error}</div>}
          {count > 0 && (
            <div className="narrow-only">
              <h2 className="list-title">Your designs</h2>
              <ul className="people">
                {[...workspace.chats.chats.values()]
                  .sort((a, b) => (b.lastMessage?.sentAt ?? "").localeCompare(a.lastMessage?.sentAt ?? ""))
                  .map((chat) => (
                    <li key={chat.roomId}>
                      <a href={href({ page: "design", roomId: chat.roomId })} style={{ color: "inherit", textDecoration: "none", flex: 1 }}>
                        <b>{chat.name}</b>
                        <small>{chat.lastMessage ? `${chat.lastMessage.senderName}: ${chat.lastMessage.preview}` : "No messages yet"}</small>
                      </a>
                      {workspace.chats.unread(chat.roomId) > 0 && <span className="unread">{workspace.chats.unread(chat.roomId)}</span>}
                    </li>
                  ))}
              </ul>
            </div>
          )}
        </div>
      </div>
      {creating && <NewDesignDialog onClose={() => setCreating(false)} />}
    </section>
  );
});
