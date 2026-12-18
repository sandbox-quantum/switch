import { observer } from "mobx-react-lite";
import { useRoute } from "../route";
import { usePlayground } from "../state/context";
import { DesignRoom } from "./DesignRoom";
import { Sidebar } from "./Sidebar";
import { Welcome } from "./Welcome";

/** The application: the designs on the left, the open design (or the welcome) filling the rest. */
export const Shell = observer(function Shell() {
  const route = useRoute();
  const { workspace } = usePlayground();
  const open = route.page === "design" ? workspace.chats.chat(route.roomId) : undefined;
  return (
    <div className="app">
      <Sidebar current={route.page === "design" ? route.roomId : null} />
      <div className="main">
        {route.page === "design" && open ? (
          <DesignRoom key={route.roomId} chat={open} />
        ) : route.page === "design" && workspace.chats.serverId !== null && workspace.chats.listError === null && workspace.chats.chats.size > 0 ? (
          <section className="surface">
            <div className="welcome">
              <div className="board-state">
                <h2>This design is not here</h2>
                <p>It may have been archived, or you are no longer in it.</p>
                <a className="btn ghost" href="#/">
                  Back to your designs
                </a>
              </div>
            </div>
          </section>
        ) : (
          <Welcome />
        )}
      </div>
    </div>
  );
});
