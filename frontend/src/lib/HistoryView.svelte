<script lang="ts">
	import Table from '$lib/Table.svelte';
	import Time from '$lib/Time.svelte';
	import { routeNames } from '$lib/enums/route';
	import Pager from './Pager.svelte';
	import { m } from './paraglide/messages';
	import type { components } from './schema';
	interface Props {
		revisions: {
			items: components['schemas']['RevisionSchema'][];
			count: number;
		};
		batch_size: number;
		page_param?: string;
	}
	let { revisions, batch_size, page_param }: Props = $props();
</script>

<Table class="w-full table-auto text-center">
	<thead>
		<tr>
			<th>{m.real_known_pig_glow()}</th><th>{m.arable_direct_swan_glow()}</th><th
				>{m.mild_full_sloth_work()}</th
			><th>{m.fuzzy_crazy_cobra_lead()}</th><th>{m.super_agent_pigeon_aim()}</th><th
				>{m.weary_spicy_fly_attend()}</th
			>
		</tr>
	</thead>
	<tbody>
		{#each revisions.items as rev, i (i)}
			<tr
				><td>{rev.index}</td><td><a href="/revision/{rev.id}">#{rev.id}</a></td><td
					>{rev.route !== null && rev.route !== undefined ? routeNames[rev.route]() : ''}</td
				><td>
					{#if rev.user}<a href="/user/{rev.user}">{rev.user}</a
						>{:else}{m.this_late_gadfly_sail()}{/if}
				</td><td>
					<Time format="relative" date={rev.date} />
				</td><td>
					{rev.message}
				</td>
			</tr>
		{/each}
	</tbody>
</Table>
<Pager page_size={batch_size} n_count={revisions.count} param_name={page_param} />
