const NICONICO_RULE_ID = 2;

async function updateNiconicoSessionRule() {
	try {
		const userSessionCookies = await chrome.cookies.getAll({
			url: 'https://www.nicovideo.jp'
		});

		let addRules = [];
		if (userSessionCookies.length > 0) {
			const cookieHeaderValue = userSessionCookies
				.map(cookie => `${cookie.name}=${cookie.value}`)
				.join('; ');

			addRules = [{
				id: NICONICO_RULE_ID,
				priority: 1,
				action: {
					type: 'modifyHeaders',
					requestHeaders: [{
						header: 'cookie',
						operation: 'set',
						value: cookieHeaderValue
					}]
				},
				condition: {
					// Only for the embed player, which as a third party frame does not get the session cookie by itself
					initiatorDomains: ['embed.nicovideo.jp'],
					// For nvapi.nicovideo.jp, require _=1 as the last parameter (which we inject) to add cookies; for others, allow anything.
					// This is because normally requests on the embed.nicovideo.jp domain expect no cookies to be used.
					// Adding cookies likely causes the JWT token or some other auth mechanism to fail.
					regexFilter: "^https://(nvapi\\.nicovideo\\.jp/.*[?&]_=1|delivery\\.domand\\.nicovideo\\.jp/.*)$",
					requestDomains: [
						'nvapi.nicovideo.jp',
						'delivery.domand.nicovideo.jp'
					],
					resourceTypes: ['xmlhttprequest', 'media']
				}
			}];
		}

		await chrome.declarativeNetRequest.updateDynamicRules({
			removeRuleIds: [NICONICO_RULE_ID],
			addRules
		});
		console.debug('DeclarativeNetRequest rules updated.');

	} catch (error) {
		console.error('Failed to update niconico cookie rules:', error);
	}
}

const TWITTER_RULE_ID = 6;

// x.com web app
const TWITTER_BEARER = 'Bearer AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA';

async function updateTwitterSessionRule() {
	try {
		const cookies = await chrome.cookies.getAll({ url: 'https://x.com' });
		const csrf = cookies.find(cookie => cookie.name === 'ct0');

		let addRules = [];
		if (csrf) {
			addRules = [{
				id: TWITTER_RULE_ID,
				priority: 1,
				action: {
					type: 'modifyHeaders',
					requestHeaders: [
						{
							header: 'cookie',
							operation: 'set',
							value: cookies.map(cookie => `${cookie.name}=${cookie.value}`).join('; ')
						},
						{ header: 'authorization', operation: 'set', value: TWITTER_BEARER },
						{ header: 'x-csrf-token', operation: 'set', value: csrf.value }
					]
				},
				condition: {
					// Only the request twitter.js makes from the embed for a tweet that the embed was refused
					initiatorDomains: ['platform.twitter.com'],
					urlFilter: '|https://x.com/i/api/graphql/*/TweetResultsByRestIds?',
					resourceTypes: ['xmlhttprequest']
				}
			}];
		}

		await chrome.declarativeNetRequest.updateDynamicRules({
			removeRuleIds: [TWITTER_RULE_ID],
			addRules
		});
	} catch (error) {
		console.error('Failed to update twitter cookie rules:', error);
	}
}

function updateSessionRules() {
	updateNiconicoSessionRule();
	updateTwitterSessionRule();
}

// Update rules on install, startup, and when the cookies change
chrome.runtime.onInstalled.addListener(updateSessionRules);
chrome.runtime.onStartup.addListener(updateSessionRules);
let updateNiconicoTimeout;
let updateTwitterTimeout;
chrome.cookies.onChanged.addListener(changeInfo => {
	if (changeInfo.cookie.domain === '.nicovideo.jp') {
		clearTimeout(updateNiconicoTimeout);
		updateNiconicoTimeout = setTimeout(updateNiconicoSessionRule, 500);
	} else if (changeInfo.cookie.domain === '.x.com') {
		clearTimeout(updateTwitterTimeout);
		updateTwitterTimeout = setTimeout(updateTwitterSessionRule, 500);
	}
});
