import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { CueReview } from "../src/review/CueReview";

const item = { id: 1, updatedAt: 9, media: { title: "Example Show" } };
const cue = { cueNumber: 12, timestamp: "00:01:00,000 --> 00:01:02,000", sourceText: "<i>Alex Martin</i>\nA-L-E-X", targetText: "<script>alert(1)</script>\nAlex Martin", sourceCueHash: "c".repeat(64), targetCueHash: "d".repeat(64), reason: "Possible unchanged name", rules: ["ambiguous_copied_source"], canApproveName: true, canApproveCue: true, decision: null, context: [{ cueNumber: 11, sourceText: "Before", targetText: "Före" }] };
const data = { planId: 1, expectedUpdatedAt: 9, sourceHash: "a".repeat(64), candidateHash: "b".repeat(64), approvalRevision: 3, decisionRevision: 4, decisionCounts: { approved: 0, retry: 0, undecided: 1 }, scope: "sonarr:42", sourceLanguage: "en", targetLanguage: "sv", items: [cue], pagination: { page: 1, pageSize: 1, total: 1 }, approvals: [{ id: 5, sourceText: "Remembered name", targetText: "Remembered name" }], actionsEnabled: true, candidateAvailable: true };
const response = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
afterEach(() => vi.unstubAllGlobals());

it("labels a verified music credit without an AI confidence score", async () => {
  const ai_triage = { verdict: "approve", reason: "Exact music credit", confidence: 1,
                      model: "test-model", provenance: "music_credit" };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ ...data, items: [{ ...cue, ai_triage }] })));
  render(<CueReview item={item} disabled={false} onMutation={vi.fn()} />);
  const notice = (await screen.findByText("Music credit verified")).parentElement;
  expect(notice).toHaveTextContent("Exact music credit");
  expect(notice).not.toHaveTextContent("confidence");
});

it.each([
  [true, "AI assessment failed"],
  [false, "AI is uncertain"],
])("distinguishes an incomplete assessment (%s) from a model verdict", async (incomplete, label) => {
  const ai_triage = { verdict: "uncertain", reason: "Assessment detail", confidence: incomplete ? 0 : 0.6,
                      model: "test-model", incomplete };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ ...data, items: [{ ...cue, ai_triage }] })));
  render(<CueReview item={item} disabled={false} onMutation={vi.fn()} />);
  const notice = (await screen.findByText(label)).parentElement;
  expect(notice).toHaveTextContent("Assessment detail");
  if (incomplete) expect(notice).not.toHaveTextContent("confidence");
  else expect(notice).toHaveTextContent("confidence 0.60");
});

it("preserves text, escapes markup and submits only identifiers and revisions using the keyboard", async () => {
  const fetch = vi.fn().mockImplementation(async (_url, init) => response(init?.method ? { outcome: "queued" } : data));
  vi.stubGlobal("fetch", fetch);
  const mutation = vi.fn();
  const user = userEvent.setup();
  const { container } = render(<CueReview item={item} disabled={false} onMutation={mutation} />);
  const accept = await screen.findByRole("button", { name: "Approve cue" });
  expect(container.querySelector("script")).toBeNull();
  expect(container.querySelector(".cue-text")?.textContent).toBe(cue.sourceText);
  expect(screen.getByText(/sonarr:42/)).toBeInTheDocument();
  accept.focus(); await user.keyboard("{Enter}");
  await waitFor(() => expect(mutation).toHaveBeenCalledWith(false, "Decision saved."));
  const request = fetch.mock.calls.find(([, init]) => init?.method === "POST")![1];
  expect(JSON.parse(request.body)).toEqual({ action: "approve_cue", requestId: expect.any(String), expectedUpdatedAt: 9, decisionRevision: 4, sourceHash: data.sourceHash, candidateHash: data.candidateHash, cueNumber: 12, targetCueHash: cue.targetCueHash, rememberPhrase: false });
});

it("blocks stale decisions until evidence refresh succeeds", async () => {
  vi.stubGlobal("fetch", vi.fn().mockImplementation(async (_url, init) => init?.method ? response({ error: { message: "Review changed" } }, 409) : response(data)));
  const user = userEvent.setup();
  render(<CueReview item={item} disabled={false} onMutation={vi.fn()} />);
  await user.click(await screen.findByRole("button", { name: "Approve cue" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Review changed");
  expect(screen.getByRole("button", { name: "Approve cue" })).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "Refresh evidence" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Approve cue" })).toBeEnabled());
});

it("shows unavailable artifacts while allowing scoped revocation", async () => {
  const missing = { ...data, items: [], candidateAvailable: false, actionsEnabled: false, unavailableReason: "Candidate unavailable" };
  const fetch = vi.fn().mockImplementation(async (_url, init) => response(init?.method ? { outcome: "revoked" } : missing));
  vi.stubGlobal("fetch", fetch);
  const user = userEvent.setup();
  render(<CueReview item={item} disabled={false} onMutation={vi.fn()} />);
  await user.click(await screen.findByRole("button", { name: "Forget approval" }));
  expect(JSON.parse(fetch.mock.calls.find(([, init]) => init?.method === "POST")![1].body)).toEqual({ action: "revoke_name", expectedUpdatedAt: 9, approvalRevision: 3, approvalId: 5 });
  expect(screen.queryByText("No unresolved cue findings in this candidate.")).toBeNull();
});

it("disables approval and revocation with global actions disabled", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(data)));
  render(<CueReview item={item} disabled onMutation={vi.fn()} />);
  expect(await screen.findByRole("button", { name: "Approve cue" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Forget approval" })).toBeDisabled();
});

it("keeps cue navigation available when mutations are disabled", async () => {
  const fetch = vi.fn().mockImplementation(async (input: RequestInfo | URL) => {
    const page = Number(new URL(String(input), "http://example.test").searchParams.get("page"));
    return response({ ...data, items: [{ ...cue, cueNumber: page }], pagination: { page, pageSize: 1, total: 2 } });
  });
  vi.stubGlobal("fetch", fetch);
  const user = userEvent.setup();
  render(<CueReview item={item} disabled onMutation={vi.fn()} />);
  const next = await screen.findByRole("button", { name: "Next issue" });
  expect(next).toBeEnabled();
  await user.click(next);
  expect(await screen.findByText("2 of 2")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Approve cue" })).toBeDisabled();
});

it("adopts a clamped page returned by the server", async () => {
  let clamped = false;
  const fetch = vi.fn().mockImplementation(async (input: RequestInfo | URL) => {
    const requested = Number(new URL(String(input), "http://example.test").searchParams.get("page"));
    if (requested === 2) clamped = true;
    const total = clamped ? 1 : 2;
    const page = Math.min(requested, total);
    return response({ ...data, items: [{ ...cue, cueNumber: page }], pagination: { page, pageSize: 1, total } });
  });
  vi.stubGlobal("fetch", fetch);
  const user = userEvent.setup();
  render(<CueReview item={item} disabled={false} onMutation={vi.fn()} />);
  await user.click(await screen.findByRole("button", { name: "Next issue" }));
  await waitFor(() => expect(screen.getByText("1 of 1")).toBeInTheDocument());
  expect(screen.queryByText("2 of 1")).not.toBeInTheDocument();
});
