import json, requests
B = __import__('os').environ.get('CAPRIOLE_BRIDGE_URL', 'http://127.0.0.1:8787')
WEATHER_TOOL = [{'type':'function','function':{'name':'get_weather','description':'Get the current weather for a city','parameters':{'type':'object','properties':{'city':{'type':'string'}},'required':['city']}}}]
ORDER_TOOL = [{'type':'function','function':{'name':'get_order_status','description':'Look up the delivery status of an order in the internal order system','parameters':{'type':'object','properties':{'order_id':{'type':'string'}},'required':['order_id']}}}]
def show(label, obj):
    print('\n===== %s =====' % label)
    print(json.dumps(obj, indent=1, ensure_ascii=False)[:2200])
r = requests.post(B+'/v1/chat/completions', json={'model':'anthropic/claude-fable-5-2-thinking','tools':WEATHER_TOOL,'tool_choice':'required','messages':[{'role':'user','content':"What's the weather in Jakarta right now? Use the get_weather tool."}]}, timeout=600)
show('(c2) Fable + tool_choice=required status %s' % r.status_code, r.json())
r = requests.post(B+'/v1/chat/completions', json={'model':'anthropic/claude-fable-5-2-thinking','tools':ORDER_TOOL,'messages':[{'role':'user','content':'Please check the status of my order ORD-77123 in the order system.'}]}, timeout=600)
show('(c3) Fable + non-searchable tool status %s' % r.status_code, r.json())
print('\nPROBES2 DONE')
