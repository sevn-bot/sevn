import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, vi } from "vitest";
import { red } from "../support/red.ts";

afterEach(cleanup);

red("W6")(
  "a channel composer preserves the explicit mention and clears only after sending",
  async () => {
    const path = "../../src/app/channels/ChannelComposer.tsx";
    const { ChannelComposer } = await import(path);
    const post = vi.fn().mockResolvedValue(undefined);
    render(
      <ChannelComposer
        members={[{ id: "bot_writer", name: "Writer" }]}
        onPost={post}
      />,
    );
    const input = screen.getByRole("textbox", { name: /message/i });
    fireEvent.change(input, { target: { value: "@Writer review minutes" } });
    fireEvent.click(screen.getByRole("button", { name: /send/i }));
    await vi.waitFor(() =>
      expect(post.mock.calls[0]?.[0]).toBe("@Writer review minutes"),
    );
    await vi.waitFor(() =>
      expect((input as HTMLTextAreaElement).value).toBe(""),
    );
  },
);
