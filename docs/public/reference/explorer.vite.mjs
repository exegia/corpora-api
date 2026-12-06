export default {
  server: {
    host: "127.0.0.1", port: 4174, strictPort: true, cors: false,
    proxy: { "/v1/graphql": "http://127.0.0.1:4000" },
  },
};
