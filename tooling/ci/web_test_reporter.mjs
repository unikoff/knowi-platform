// Preserve node:test events and failure details separately from application output.
export default async function* (source) {
  for await (const event of source) {
    if (["test:start", "test:pass", "test:fail", "test:diagnostic", "test:stderr", "test:stdout"].includes(event.type)) {
      yield `@@KNOWI_TEST_EVENT@@${JSON.stringify(event, (_key, value) => value instanceof Error ? {name: value.name, message: value.message, stack: value.stack, code: value.code, cause: value.cause, failureType: value.failureType} : value)}\n`;
    }
  }
}
