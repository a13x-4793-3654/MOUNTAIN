import { makeStyles, tokens } from "@fluentui/react-components";

export const useDirectoryStyles = makeStyles({
  root: { display: "flex", flexDirection: "column", gap: "18px", minWidth: 0 },
  columns: {
    display: "grid", gridTemplateColumns: "minmax(220px, 300px) minmax(0, 1fr)", gap: "20px",
    "@media (max-width: 1000px)": { gridTemplateColumns: "minmax(0, 1fr)" },
  },
  card: {
    display: "flex", flexDirection: "column", gap: "12px", padding: "18px",
    border: `1px solid ${tokens.colorNeutralStroke2}`, borderRadius: tokens.borderRadiusLarge,
    backgroundColor: tokens.colorNeutralBackground1, minWidth: 0, overflowWrap: "anywhere",
  },
  row: { display: "flex", flexWrap: "wrap", gap: "10px", alignItems: "center" },
  stack: { display: "flex", flexDirection: "column", gap: "12px", minWidth: 0 },
  grid: {
    display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 280px), 1fr))", gap: "14px",
  },
  heading: { margin: 0, fontSize: "20px" },
  subheading: { margin: 0, fontSize: "16px" },
  muted: { color: tokens.colorNeutralForeground2, lineHeight: "1.7", margin: 0 },
  identity: { display: "grid", gridTemplateColumns: "max-content minmax(0, 1fr)", gap: "6px 16px", margin: 0 },
  value: { margin: 0, whiteSpace: "pre-wrap", overflowWrap: "anywhere", maxHeight: "240px", overflowY: "auto" },
  list: { listStyleType: "none", margin: 0, padding: 0, display: "flex", flexDirection: "column", gap: "8px" },
  userButton: { width: "100%", justifyContent: "start", textAlign: "left", whiteSpace: "normal" },
  attribute: { borderTop: `1px solid ${tokens.colorNeutralStroke2}`, paddingTop: "12px" },
  scroll: { maxHeight: "460px", overflowY: "auto", minWidth: 0 },
  // Fluent's DialogBody caps its height and scrolls DialogContent; scrolling the surface hides the title.
  dialog: { maxWidth: "min(96vw, 720px)" },
  fieldset: { border: 0, padding: 0, margin: 0, minWidth: 0 },
});
