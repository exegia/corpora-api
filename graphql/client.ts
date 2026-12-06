import { ApolloClient, HttpLink, InMemoryCache } from "@apollo/client";

export function createCorporaClient(uri: string, bearerToken?: string) {
  return new ApolloClient({
    link: new HttpLink({
      uri,
      headers: bearerToken ? { Authorization: `Bearer ${bearerToken}` } : {},
    }),
    cache: new InMemoryCache(),
    dataMasking: true,
    // A corpus can become private between reads.
    defaultOptions: {
      query: { fetchPolicy: "no-cache" },
      watchQuery: { fetchPolicy: "no-cache" },
      mutate: { fetchPolicy: "no-cache" },
    },
  });
}
