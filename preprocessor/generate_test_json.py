import json
import sys
import os

# Add parent directory to path to import system_prompt
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'agent'))

from system_prompt import SYSTEM_PROMPT

# Create the JSON body
json_body = {
    "text": SYSTEM_PROMPT,
    "metadata": {
        "source": "agent/system_prompt.py",
        "type": "system_prompt",
        "agent_name": "Arca",
        "company": "Disha Communications",
        "version": "1.0"
    }
}

# Write to file
output_file = os.path.join(os.path.dirname(__file__), "test_insert_system_prompt.json")
with open(output_file, 'w', encoding='utf-8') as f:
    json.dump(json_body, f, indent=2, ensure_ascii=False)

print(f"JSON file created: {output_file}")
print(f"Text length: {len(SYSTEM_PROMPT)} characters")

