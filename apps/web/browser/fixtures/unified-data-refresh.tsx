import "../../src/styles.css";
import { createRoot } from "react-dom/client";
import { OperatorDataPage } from "../../src/operator/OperatorDataPage";
import { WorkspaceQueryProvider } from "../../src/shell/WorkspaceQueryProvider";
createRoot(document.getElementById("root")!).render(<WorkspaceQueryProvider researcherId="operator-fixture"><main className="console-workspace mx-auto max-w-[1280px] p-8"><OperatorDataPage /></main></WorkspaceQueryProvider>);
