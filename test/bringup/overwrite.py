# Read the current config
with open('config.ini', 'r') as file:
    data = file.read()

# Replace the commented out line with our forced shuttle
data = data.replace('# force_shuttle = tt06', 'force_shuttle = ttsky25a')

# Write the fixed data back
with open('config.ini', 'w') as file:
    file.write(data)

print("Config updated successfully!")