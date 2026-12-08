import json, requests
B = __import__('os').environ.get('CAPRIOLE_BRIDGE_URL', 'http://127.0.0.1:8787')
ORDER_TOOL = [{'type':'function','function':{'name':'get_order_status','description':'Look up the delivery status of an order in the internal order system','parameters':{'type':'object','properties':{'order_id':{'type':'string'}},'required':['order_id']}}}]
r = requests.post(B+'/v1/chat/completions', json={'model':'anthropic/claude-fable-5-2-thinking','tools':ORDER_TOOL,'stream':True,'messages':[{'role':'user','content':'Please check the status of my order ORD-77123 in the order system.'}]}, stream=True, timeout=600)
print('===== (g2) streaming tool-call (order tool) status %s =====' % r.status_code)
for line in r.iter_lines(decode_unicode=True):
    if not line or not line.startswith('data:'):
        continue
    p = line[5:].strip()
    if p == '[DONE]':
        print('  [DONE]'); break
    print('  chunk:', p[:500])
print('PROBES3 DONE')
