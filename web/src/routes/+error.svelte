<script lang="ts">
  /**
   * The one error page. Without it SvelteKit drew its bare default, with no
   * title, so a mistyped address showed the address in the tab and nothing
   * that led back into the app.
   */
  import { page } from '$app/stores';

  const missing = $derived($page.status === 404);
</script>

<svelte:head><title>{missing ? 'Not found' : 'Error'} · Sieve</title></svelte:head>

<main class="error">
  <h1>{missing ? 'There is no page here' : 'Something went wrong'}</h1>
  <p>
    {missing
      ? 'The address may be mistyped, or the page has moved.'
      : ($page.error?.message ?? 'The page could not be drawn.')}
  </p>
  <p><a href="/seats">Go to the seats</a></p>
</main>

<style>
  .error {
    max-width: 36rem;
    margin: 4rem auto;
    padding: 0 1.5rem;
  }
  h1 {
    font-size: 1.4rem;
    margin: 0 0 0.6rem;
  }
  p {
    color: var(--muted);
  }
  a {
    color: var(--accent);
  }
</style>
