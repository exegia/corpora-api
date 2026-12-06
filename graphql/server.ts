import { readFileSync } from "node:fs";
import { createServer } from "node:http";
import { pathToFileURL } from "node:url";
import { ApolloServer } from "@apollo/server";
import { ApolloServerPluginDrainHttpServer } from "@apollo/server/plugin/drainHttpServer";
import { expressMiddleware } from "@as-integrations/express5";
import express from "express";
import { corporaApi, resolvers, type Context } from "./api.ts";

export async function startGateway(origin: URL, port: number) {
  const app = express();
  app.set("env", "production");
  const httpServer = createServer(app);
  const apollo = new ApolloServer<Context>({
    typeDefs: readFileSync(new URL("./schema.graphql", import.meta.url), "utf8"),
    resolvers,
    includeStacktraceInErrorResponses: false,
    plugins: [ApolloServerPluginDrainHttpServer({ httpServer })],
  });
  await apollo.start();
  app.use("/v1/graphql", express.json({ limit: 4_100_000 }), expressMiddleware(apollo, {
    context: async ({ req, res }) => {
      res.setHeader("Cache-Control", "no-store");
      return { api: corporaApi(origin, req.headers.authorization) };
    },
  }));
  await new Promise<void>((resolve, reject) => {
    httpServer.once("error", reject).listen(port, "127.0.0.1", resolve);
  });
  const address = httpServer.address();
  if (!address || typeof address === "string") throw new Error("Missing TCP listener.");
  return { url: `http://127.0.0.1:${address.port}/v1/graphql`, stop: () => apollo.stop() };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const origin = new URL(process.env.CORPORA_API_ORIGIN ?? "http://127.0.0.1:8000");
  const gateway = await startGateway(origin, Number(process.env.PORT ?? 4000));
  console.log(`GraphQL listening at ${gateway.url}`);
}
