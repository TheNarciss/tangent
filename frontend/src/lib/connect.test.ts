import { beforeEach, describe, expect, it } from "vitest";

import { clearConnectRequest, pendingConnectRequest } from "./connect";

describe("the connector's request", () => {
  beforeEach(() => sessionStorage.clear());

  it("survives a sign-in that comes back on another page", () => {
    expect(pendingConnectRequest({ pathname: "/connect", search: "?request=abc" })).toBe("abc");
    expect(pendingConnectRequest({ pathname: "/", search: "?oauth=success" })).toBe("abc");
  });

  it("is forgotten once answered", () => {
    pendingConnectRequest({ pathname: "/connect", search: "?request=abc" });
    clearConnectRequest();
    expect(pendingConnectRequest({ pathname: "/", search: "" })).toBeNull();
  });

  it("is only read on its own page", () => {
    expect(pendingConnectRequest({ pathname: "/comptes", search: "?request=abc" })).toBeNull();
  });
});
